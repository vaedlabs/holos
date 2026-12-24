"""State that must be right lives in Postgres (Plan C.11, C.13, C.17).

Sessions, in-flight leases, principal flags, rate counters, spend and credit
reservations, pending writes and request claims.

Every operation runs in its own short transaction and uses the database clock
(`now()`), so several processes can share the store and no connection is held
between calls. Concurrency is handled by single atomic statements (upserts and
conditional updates) or by row locks (`SELECT ... FOR UPDATE`), never by Python locks.
"""

import hashlib
import json
import random
import secrets
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.config import limits
from app.data.liveness import alive_sql
from app.data.stream_store import held_s


def hash_session_id(raw_id: str) -> str:
    """The DB stores sha256(id), never the cookie value (Plan C.6)."""
    return hashlib.sha256(raw_id.encode()).hexdigest()


@dataclass(frozen=True)
class SessionInfo:
    id_hash: str
    mode: str
    user_id: int | None
    ip_key: str
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class RateResult:
    allowed: bool
    count: int
    retry_after: int  # seconds until the window resets


@dataclass(frozen=True)
class Counter:
    """One request counted at admission. Without `window_start`, windows are fixed and
    aligned to the Unix epoch, so day windows start at 00:00 UTC."""

    key: str
    window: timedelta
    limit: int
    name: str  # which limit refused, for the caller's message
    window_start: datetime | None = None


@dataclass(frozen=True)
class AdmitResult:
    admitted: bool
    refused_by: str | None = None  # duplicate, lease, ip_slot, global_slot or a Counter name
    retry_after: int = 0


@dataclass(frozen=True)
class SpendKey:
    """One spend row to reserve against. The caller picks the period bucket (P4.3)."""

    key: str
    period: str  # "day" or "month" (C.11)
    period_start: datetime
    cap_usd: Decimal | None = None
    cap_credits: int | None = None
    name: str = ""  # which cap, for the caller's message


@dataclass(frozen=True)
class Reservation:
    keys: tuple[SpendKey, ...]
    usd: Decimal
    credits: int


@dataclass(frozen=True)
class ConfirmResult:
    status_code: int
    body: dict[str, Any]


# A block reason, or None to allow (the gate runs again at confirm time, C.17)
Regate = Callable[[dict[str, Any]], Awaitable[str | None]]
# Inserts the log row inside the confirm transaction and returns the confirmation
CommitWrite = Callable[[AsyncSession, dict[str, Any]], Awaitable[dict[str, Any]]]

_SESSION_COLUMNS = "id_hash, mode, user_id, ip_key, created_at, expires_at"

_HIT = text(  # clock: data_rules
    "INSERT INTO rate_counters (key, window_start, count) VALUES (:key, "
    "COALESCE(CAST(:start AS timestamptz), "
    "to_timestamp(floor(extract(epoch FROM now()) / :s) * :s)), 1) "
    "ON CONFLICT (key, window_start) DO UPDATE SET count = rate_counters.count + 1 "
    "RETURNING count, "
    "ceil(extract(epoch FROM window_start + make_interval(secs => :s) - now()))"
)

# A lease is held while its worker's lock is held and the request deadline and grace (from
# taken_at) haven't passed (R24, E097: no TTL). A dead worker's lease is free the moment its
# lock goes; a frozen one's at the deadline (clock: request_deadline). Only the row's own
# columns and pg_locks: a competing upsert re-reads the row at its latest version, where a
# subquery on chat_requests would read the statement's older snapshot (three leases at once)
# clock: request_deadline
_HELD = ("(inflight_leases.taken_at + make_interval(secs => :held) > clock_timestamp() "
         f"AND {alive_sql('inflight_leases.worker_key')})")

_LEASE_UPSERT = text(
    "INSERT INTO inflight_leases (principal_key, trace_id, worker_key) "
    "VALUES (:key, :trace, :worker) "
    "ON CONFLICT (principal_key) DO UPDATE SET trace_id = excluded.trace_id, "
    "worker_key = excluded.worker_key, taken_at = clock_timestamp() "
    f"WHERE NOT {_HELD} "
    "RETURNING trace_id"
)

_SLOT_INSERT = text(
    "INSERT INTO inflight_leases (principal_key, trace_id, worker_key) "
    "VALUES (:key, :trace, :worker) ON CONFLICT DO NOTHING RETURNING trace_id"
)
_SLOT_TAKE_OVER = text(
    "UPDATE inflight_leases SET trace_id = :trace, worker_key = :worker, "
    f"taken_at = clock_timestamp() WHERE principal_key = :key AND NOT {_HELD} "
    "RETURNING trace_id"
)
# For the jobs (C.19): a lease nobody holds any more
PURGE_LEASES = f"DELETE FROM inflight_leases WHERE NOT {_HELD}"


def _not_negative(**amounts) -> None:
    """A negative reservation or settlement would free budget that was never spent."""
    bad = [name for name, value in amounts.items() if value < 0]
    if bad:
        raise ValueError(f"amounts must not be negative: {', '.join(bad)}")


class _Refused(Exception):
    """Rolls back a transaction that couldn't take everything it needed."""

    def __init__(self, retry_after: int = 0, by: str = ""):
        self.retry_after = retry_after
        self.by = by


def _window_seconds(window: timedelta) -> int:
    seconds = int(window.total_seconds())
    if seconds < 1:
        raise ValueError("window must be at least 1 second")
    return seconds


class StateStore:
    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    def __init__(self, engine: AsyncEngine):
        self._engine = engine

    # --- Sessions (C.6) ---

    async def create_session(
        self, mode: str, ip_key: str, user_id: int | None = None
    ) -> tuple[str, SessionInfo]:
        """Create a session; returns (cookie value, session). Only the hash is stored."""
        if (mode == "account") != (user_id is not None):
            raise ValueError("account sessions need a user_id; guest sessions must not have one")
        raw_id = secrets.token_urlsafe(32)  # 256 bits
        ttl = limits.GUEST_SESSION_TTL if mode == "guest" else limits.ACCOUNT_SESSION_IDLE
        async with self._engine.begin() as conn:
            row = (await conn.execute(
                text(
                    "INSERT INTO sessions (id_hash, mode, user_id, ip_key, expires_at) "
                    "VALUES (:h, :mode, :uid, :ip, now() + :ttl) "
                    f"RETURNING {_SESSION_COLUMNS}"
                ),
                {"h": hash_session_id(raw_id), "mode": mode, "uid": user_id, "ip": ip_key,
                 "ttl": ttl},
            )).one()
        return raw_id, SessionInfo(*row)

    async def touch_session(self, raw_id: str) -> SessionInfo | None:
        """Mark a live session as used. Accounts slide the 7-day idle timeout, capped
        at 30 days from creation; guests keep their absolute 240 minutes. An inactive
        account's session is no session, however it was switched off."""
        async with self._engine.begin() as conn:
            row = (await conn.execute(
                text(
                    "UPDATE sessions SET last_seen_at = now(), expires_at = CASE "
                    "WHEN mode = 'account' THEN LEAST(created_at + :max, now() + :idle) "
                    "ELSE expires_at END "
                    "WHERE id_hash = :h AND expires_at > now() AND (user_id IS NULL OR "
                    "EXISTS (SELECT 1 FROM users WHERE id = sessions.user_id AND is_active)) "
                    f"RETURNING {_SESSION_COLUMNS}"
                ),
                {"h": hash_session_id(raw_id), "max": limits.ACCOUNT_SESSION_MAX,
                 "idle": limits.ACCOUNT_SESSION_IDLE},
            )).one_or_none()
        return SessionInfo(*row) if row else None

    async def end_session(self, raw_id: str) -> bool:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                text("DELETE FROM sessions WHERE id_hash = :h"), {"h": hash_session_id(raw_id)}
            )
        return result.rowcount == 1

    async def end_user_sessions(self, user_id: int) -> int:
        """Log out everywhere (POST /auth/logout-all)."""
        async with self._engine.begin() as conn:
            result = await conn.execute(
                text("DELETE FROM sessions WHERE user_id = :uid"), {"uid": user_id}
            )
        return result.rowcount

    async def set_active(self, user_id: int, active: bool) -> bool:
        """Deactivate an account, ending all its sessions in the same transaction, or
        activate it again. Who may do this, and why, is decided elsewhere (Part E #48).
        A request already running finishes; nothing new is accepted. False: no such
        account."""
        async with self._engine.begin() as conn:
            found = (await conn.execute(
                text("UPDATE users SET is_active = :a WHERE id = :uid"),
                {"a": active, "uid": user_id})).rowcount == 1
            if found and not active:
                await conn.execute(text("DELETE FROM sessions WHERE user_id = :uid"),
                                   {"uid": user_id})
        return found

    async def purge_expired_sessions(self) -> int:
        async with self._engine.begin() as conn:
            result = await conn.execute(text("DELETE FROM sessions WHERE expires_at <= now()"))
        return result.rowcount

    # --- In-flight leases (C.13) ---

    async def _take_lease(self, conn: AsyncConnection, key: str, trace_id: str,
                          worker_key: int | None) -> None:
        taken = await conn.execute(
            _LEASE_UPSERT, {"key": key, "trace": trace_id, "held": held_s(),
                            "worker": worker_key}
        )
        if taken.one_or_none() is None:
            raise _Refused(await self._seconds_left(conn, [key]), "lease")

    async def _take_ip_slot(self, conn: AsyncConnection, ip_key: str, trace_id: str,
                            worker_key: int | None) -> None:
        slots = [f"ip:{ip_key}:{n}" for n in range(limits.INFLIGHT_PER_GUEST_IP)]
        await self._take_slot(conn, slots, trace_id, "ip_slot", worker_key)

    async def _take_global_slot(self, conn: AsyncConnection, count: int, trace_id: str,
                                worker_key: int | None) -> None:
        # Start at a random slot, so requests at the same moment rarely wait on one row
        first = random.randrange(count)
        slots = [f"global:{(first + n) % count}" for n in range(count)]
        await self._take_slot(conn, slots, trace_id, "global_slot", worker_key)

    async def _take_slot(
        self, conn: AsyncConnection, slots: list[str], trace_id: str, name: str,
        worker_key: int | None,
    ) -> None:
        """Take the first free slot. Not the lease upsert: ON CONFLICT DO UPDATE locks
        the row even when its WHERE fails, so each taken slot passed over would stay
        locked to the end of the transaction, and two requests scanning in different
        orders deadlock. INSERT ... DO NOTHING and a conditional UPDATE keep no lock on
        a row they don't take, so a transaction never waits while holding a slot."""
        params = {"trace": trace_id, "held": held_s(), "worker": worker_key}
        for slot in slots:
            for statement in (_SLOT_INSERT, _SLOT_TAKE_OVER):
                taken = await conn.execute(statement, {**params, "key": slot})
                if taken.one_or_none() is not None:
                    return
        raise _Refused(await self._seconds_left(conn, slots, soonest=True), name)

    @staticmethod
    async def _seconds_left(conn: AsyncConnection, keys: list[str], soonest: bool = False) -> int:
        """Until the holders' request deadlines: the latest a lease can be held (advice in
        Retry-After, clock: retry_after_hints)."""
        agg = "min" if soonest else "max"
        # clock_timestamp(), not now(): now() is when this transaction began, which may be
        # before it waited on the winner's row
        seconds = await conn.scalar(  # clock: request_deadline
            text(
                f"SELECT ceil(extract(epoch FROM {agg}(taken_at) "
                "+ make_interval(secs => :held) - clock_timestamp())) "
                "FROM inflight_leases WHERE principal_key = ANY(:keys)"
            ),
            {"keys": keys, "held": held_s()},
        )
        return max(int(seconds or 0), 1)

    async def release_lease(
        self, principal_key: str, trace_id: str, ip_key: str | None = None
    ) -> None:
        """Delete only the leases this request holds (same trace_id): the principal's,
        its IP slot and its global slot."""
        async with self._engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM inflight_leases WHERE trace_id = :trace "
                    "AND (principal_key = :key OR principal_key LIKE :slots "
                    "OR principal_key LIKE 'global:%')"
                ),
                {"trace": trace_id, "key": principal_key,
                 "slots": f"ip:{ip_key}:%" if ip_key else ""},
            )

    # --- Admission (C.2 stage 6, C.13) ---

    async def admit(
        self,
        principal_key: str,
        trace_id: str,
        *,
        ip_key: str | None = None,
        global_slots: int = 0,
        counters: tuple[Counter, ...] = (),
        claim: tuple[uuid.UUID, int | None] | None = None,
        worker_key: int | None = None,
    ) -> AdmitResult:
        """Everything a chat request takes, in one transaction: the request claim
        (`chat_requests`), the principal's lease, an IP slot (guests), a global slot,
        and one count on every counter. All or nothing: a refused request holds no lease and
        counts nowhere, and a refused claim can be sent again."""
        try:
            async with self._engine.begin() as conn:
                if claim is not None and not await self._claim(conn, principal_key, *claim,
                                                               trace_id, worker_key):
                    raise _Refused(by="duplicate")
                await self._take_lease(conn, principal_key, trace_id, worker_key)
                if ip_key is not None:
                    await self._take_ip_slot(conn, ip_key, trace_id, worker_key)
                if global_slots:
                    await self._take_global_slot(conn, global_slots, trace_id, worker_key)
                for counter in counters:
                    count, retry_after = await self._hit(conn, counter.key, counter.window,
                                                         counter.window_start)
                    if count > counter.limit:
                        raise _Refused(retry_after, counter.name)
        except _Refused as refused:
            return AdmitResult(False, refused.by, refused.retry_after)
        return AdmitResult(True)

    # --- Principal flags (C.16) ---

    async def set_crisis(self, principal_key: str) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO principal_flags (principal_key, crisis_at) VALUES (:key, now()) "
                    "ON CONFLICT (principal_key) DO UPDATE SET crisis_at = now()"
                ),
                {"key": principal_key},
            )

    async def crisis_active(self, principal_key: str) -> bool:
        async with self._engine.connect() as conn:
            found = await conn.scalar(
                text(
                    "SELECT 1 FROM principal_flags WHERE principal_key = :key "
                    "AND crisis_at > now() - :ttl"
                ),
                {"key": principal_key, "ttl": limits.CRISIS_FLAG_TTL},
            )
        return found is not None

    async def purge_expired_flags(self) -> int:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                text("DELETE FROM principal_flags WHERE crisis_at IS NULL "
                     "OR crisis_at <= now() - :ttl"),
                {"ttl": limits.CRISIS_FLAG_TTL},
            )
        return result.rowcount

    # --- Rate counters ---

    async def hit_rate(
        self, key: str, window: timedelta, limit: int, window_start: datetime | None = None
    ) -> RateResult:
        """Count one request in the current fixed window; allowed while count <= limit.
        `window_start` pins the window (a guest session's lifetime starts at creation)."""
        if limit < 0:
            raise ValueError("limit must be at least 0")
        async with self._engine.begin() as conn:
            count, retry_after = await self._hit(conn, key, window, window_start)
        return RateResult(count <= limit, count, retry_after)

    @staticmethod
    async def _hit(
        conn: AsyncConnection, key: str, window: timedelta, window_start: datetime | None
    ) -> tuple[int, int]:
        count, retry_after = (await conn.execute(
            _HIT, {"key": key, "s": _window_seconds(window), "start": window_start}
        )).one()
        return count, max(int(retry_after), 1)

    async def unhit(self, key: str, window: timedelta) -> None:
        """Take back one count from the current window (a login that succeeded)."""
        seconds = _window_seconds(window)
        async with self._engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE rate_counters SET count = GREATEST(count - 1, 0) "
                    "WHERE key = :key AND window_start = "
                    "to_timestamp(floor(extract(epoch FROM now()) / :s) * :s)"
                ),
                {"key": key, "s": seconds},
            )

    async def peek_rate(self, key: str, window: timedelta) -> int:
        """The count in the current fixed window, without counting a request."""
        seconds = _window_seconds(window)
        async with self._engine.connect() as conn:
            count = (await conn.execute(
                text(
                    "SELECT count FROM rate_counters WHERE key = :key AND window_start = "
                    "to_timestamp(floor(extract(epoch FROM now()) / :s) * :s)"
                ),
                {"key": key, "s": seconds},
            )).scalar_one_or_none()
        return count or 0

    # --- Spend and search credits (C.13) ---

    async def reserve(
        self, keys: list[SpendKey], usd: Decimal = Decimal("0"), credits: int = 0
    ) -> Reservation | None:
        """Reserve against every key, or none: if any cap would be passed, nothing is
        reserved and None is returned. Keys are locked in a fixed order so two
        reservations can't deadlock."""
        _not_negative(usd=usd, credits=credits)
        ordered = tuple(sorted(keys, key=lambda k: (k.key, k.period, k.period_start)))
        try:
            async with self._engine.begin() as conn:
                for k in ordered:
                    await self._reserve_one(conn, k, usd, credits)
        except _Refused:
            return None
        return Reservation(ordered, usd, credits)

    async def _reserve_one(
        self, conn: AsyncConnection, k: SpendKey, usd: Decimal, credits: int
    ) -> None:
        where = {"key": k.key, "period": k.period, "start": k.period_start}
        await conn.execute(
            text(
                "INSERT INTO spend (key, period, period_start) VALUES (:key, :period, :start) "
                "ON CONFLICT DO NOTHING"
            ),
            where,
        )
        caps = []
        if k.cap_usd is not None:
            caps.append("cost_usd + reserved_usd + :usd <= :cap_usd")
        if k.cap_credits is not None:
            caps.append("search_credits + reserved_credits + :credits <= :cap_credits")
        updated = await conn.execute(
            text(
                "UPDATE spend SET reserved_usd = reserved_usd + :usd, "
                "reserved_credits = reserved_credits + :credits "
                "WHERE key = :key AND period = :period AND period_start = :start"
                + "".join(f" AND {c}" for c in caps)
                + " RETURNING key"
            ),
            {**where, "usd": usd, "credits": credits, "cap_usd": k.cap_usd,
             "cap_credits": k.cap_credits},
        )
        if updated.one_or_none() is None:
            raise _Refused()

    async def settle(
        self,
        reservation: Reservation,
        usd: Decimal,
        tokens_in: int = 0,
        tokens_out: int = 0,
        credits: int = 0,
    ) -> None:
        """Replace the reservation with what the call actually cost."""
        _not_negative(usd=usd, tokens_in=tokens_in, tokens_out=tokens_out, credits=credits)
        async with self._engine.begin() as conn:
            for k in reservation.keys:
                await conn.execute(
                    text(
                        "UPDATE spend SET "
                        "reserved_usd = GREATEST(reserved_usd - :r_usd, 0), "
                        "reserved_credits = GREATEST(reserved_credits - :r_credits, 0), "
                        "cost_usd = cost_usd + :usd, search_credits = search_credits + :credits, "
                        "tokens_in = tokens_in + :t_in, tokens_out = tokens_out + :t_out "
                        "WHERE key = :key AND period = :period AND period_start = :start"
                    ),
                    {"r_usd": reservation.usd, "r_credits": reservation.credits, "usd": usd,
                     "credits": credits, "t_in": tokens_in, "t_out": tokens_out, "key": k.key,
                     "period": k.period, "start": k.period_start},
                )

    async def cancel(self, reservation: Reservation) -> None:
        """Give a reservation back when the call never ran."""
        await self.settle(reservation, Decimal("0"))

    async def first_over_cap(self, keys: list[SpendKey]) -> SpendKey | None:
        """The first key whose spend plus open reservations has reached its USD cap.
        A read, not a reservation: admission refuses a request that has nothing left,
        and the reservation before each call (reserve) is what holds the cap."""
        async with self._engine.connect() as conn:
            for k in keys:
                if k.cap_usd is None:
                    continue
                used = await conn.scalar(
                    text(
                        "SELECT cost_usd + reserved_usd FROM spend "
                        "WHERE key = :key AND period = :period AND period_start = :start"
                    ),
                    {"key": k.key, "period": k.period, "start": k.period_start},
                )
                if used is not None and used >= k.cap_usd:
                    return k
        return None

    async def spend(self, key: str, period: str, period_start: datetime) -> dict[str, Any] | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(
                text(
                    "SELECT cost_usd, reserved_usd, search_credits, reserved_credits, "
                    "tokens_in, tokens_out FROM spend "
                    "WHERE key = :key AND period = :period AND period_start = :start"
                ),
                {"key": key, "period": period, "start": period_start},
            )).mappings().one_or_none()
        return dict(row) if row else None

    # --- Pending writes (C.17) ---

    async def stage_write(
        self, user_id: int, kind: str, payload: dict[str, Any], profile_hash: str, trace_id: str
    ) -> uuid.UUID:
        async with self._engine.begin() as conn:
            pending = await stage_pending(conn, user_id, kind, payload, profile_hash, trace_id)
        return pending.write_id

    async def confirm_write(
        self, write_id: uuid.UUID, user_id: int, regate: Regate, commit: CommitWrite
    ) -> ConfirmResult:
        """Confirm a pending write in one transaction (C.17). Any failure rolls back
        everything and the write stays pending. A repeat confirm returns the stored
        result with its original status code. `regate` and `commit` get the payload with
        its `kind` and `staged_at` (when the person said it)."""
        async with self._engine.begin() as conn:
            row = await self._decidable(conn, write_id, user_id)
            if row is None:
                return ConfirmResult(404, NOT_FOUND)
            if row["status"] != "pending":
                return ConfirmResult(row["result"]["status_code"], row["result"]["body"])

            payload = {"kind": row["kind"], "staged_at": row["created_at"], **row["payload"]}
            reason = await regate(payload)
            if reason is not None:
                blocked = {"code": "blocked", "message": f"Not logged: {reason}"}
                await _decide(conn, user_id, row, write_id, "discarded", 409, blocked)
                return ConfirmResult(409, blocked)

            async with AsyncSession(bind=conn) as session:
                body = await commit(session, payload)
                await session.flush()
            await _decide(conn, user_id, row, write_id, "committed", 200, body)
            return ConfirmResult(200, body)

    async def discard_write(self, write_id: uuid.UUID, user_id: int) -> ConfirmResult:
        """The person chose not to log it ("Don't log"). Repeats, and an entry that was
        never logged anyway, get the same 200; a logged one can't be taken back here."""
        async with self._engine.begin() as conn:
            row = await self._decidable(conn, write_id, user_id)
            if row is None:
                return ConfirmResult(404, NOT_FOUND)
            if row["status"] == "committed":
                return ConfirmResult(409, {"code": "logged",
                                           "message": "This entry is already logged."})
            if row["status"] == "pending":
                await _decide(conn, user_id, row, write_id, "discarded", 409, DISCARDED)
        return ConfirmResult(200, {"discarded": True})

    @staticmethod
    async def _decidable(conn: AsyncConnection, write_id: uuid.UUID, user_id: int):
        return (await conn.execute(
            text("SELECT kind, payload, status, result, created_at, trace_id "
                 "FROM pending_writes WHERE id = :id AND user_id = :uid FOR UPDATE"),
            {"id": write_id, "uid": user_id},
        )).mappings().one_or_none()

    # --- Request claims (C.5) ---

    async def claim_request(
        self, principal_key: str, client_request_id: uuid.UUID, user_id: int | None,
        trace_id: str, worker_key: int | None = None,
    ) -> bool:
        """True for the first claim of (principal, client_request_id); False for a
        duplicate. The claim is the request's `chat_requests` row (Part E #34)."""
        async with self._engine.begin() as conn:
            return await self._claim(conn, principal_key, client_request_id, user_id, trace_id,
                                     worker_key)

    @staticmethod
    async def _claim(
        conn: AsyncConnection, principal_key: str, client_request_id: uuid.UUID,
        user_id: int | None, trace_id: str, worker_key: int | None,
    ) -> bool:
        """The request, with the key of the process that will run it (the one admitting)."""
        claimed = await conn.execute(
            text(
                "INSERT INTO chat_requests (principal_key, client_request_id, user_id, "
                "trace_id, worker_key) VALUES (:key, :rid, :uid, :trace, :worker) "
                "ON CONFLICT DO NOTHING RETURNING trace_id"
            ),
            {"key": principal_key, "rid": client_request_id, "uid": user_id, "trace": trace_id,
             "worker": worker_key},
        )
        return claimed.one_or_none() is not None


@dataclass(frozen=True)
class Pending:
    write_id: uuid.UUID
    at: datetime  # when the person said it: the confirm card's date and time


NOT_FOUND = {"code": "not_found", "message": "There is no such entry to confirm."}
DISCARDED = {"code": "discarded", "message": "You chose not to log this entry. "
             "Log it again if you want it."}
REPLACED = {"code": "replaced", "message": "A newer entry replaced this one. "
            "Please log it again if you still want it."}


async def _decide(conn: AsyncConnection, user_id: int, row: Mapping[str, Any],
                  write_id: uuid.UUID, status: str, status_code: int,
                  body: dict[str, Any]) -> None:
    """The entry's answer, kept a day for repeat taps; a discarded entry's content goes.
    Its card in the history follows (C.17 "Cards in history")."""
    await mark_cards(conn, user_id, [(row["trace_id"], str(write_id),
                                      card_state(status, body))])
    await conn.execute(
        text("UPDATE pending_writes SET status = :status, result = CAST(:result AS json), "
             "confirmed_at = now(), expires_at = now() + :kept, payload = CASE "
             "WHEN :discarded THEN CAST('{}' AS json) ELSE payload END "
             "WHERE id = :id"),
        {"status": status, "result": _json({"status_code": status_code, "body": body}),
         "kept": limits.DECIDED_WRITE_KEPT, "discarded": status == "discarded", "id": write_id})


async def stage_pending(
    conn: AsyncConnection, user_id: int, kind: str, payload: dict[str, Any], profile_hash: str,
    trace_id: str,
) -> Pending:
    """A write that waits for the person's decision (C.17), inside the caller's
    transaction: a chat turn stages it with the turn's messages. It has no time limit;
    it replaces the waiting entries of its kind from earlier turns, so one turn's entries
    of each kind wait (owner, 7 Nov 2026, Part E #50)."""
    replaced = (await conn.execute(
        text("UPDATE pending_writes SET status = 'discarded', result = CAST(:result AS json), "
             "confirmed_at = now(), expires_at = now() + :kept, payload = CAST('{}' AS json) "
             "WHERE user_id = :uid AND kind = :kind AND status = 'pending' "
             "AND trace_id <> :trace RETURNING id, trace_id"),
        {"result": _json({"status_code": 410, "body": REPLACED}),
         "kept": limits.DECIDED_WRITE_KEPT, "uid": user_id, "kind": kind, "trace": trace_id},
    )).all()
    await mark_cards(conn, user_id, [(r.trace_id, str(r.id), "replaced") for r in replaced])
    row = (await conn.execute(
        text(
            "INSERT INTO pending_writes (id, user_id, kind, payload, profile_hash, "
            "trace_id) VALUES (:id, :uid, :kind, CAST(:payload AS json), :hash, :trace) "
            "RETURNING id, created_at"
        ),
        {"id": uuid.uuid4(), "uid": user_id, "kind": kind, "payload": _json(payload),
         "hash": profile_hash, "trace": trace_id},
    )).one()
    return Pending(row.id, row.created_at)


def card_state(status: str, body: Mapping[str, Any] | None) -> str:
    """A held entry's card in the history, from its decision (C.17 "Cards in history")."""
    if status == "pending":
        return "waiting"
    if status == "committed":
        return "logged"
    code = (body or {}).get("code")
    return code if code in ("discarded", "blocked", "replaced") else "discarded"


async def card_states(conn: AsyncConnection, user_id: int, write_ids: list[str]
                      ) -> dict[str, str]:
    """Each entry's card state, holding its row lock until the caller commits; one that's
    gone can't be confirmed any more."""
    rows = (await conn.execute(
        text("SELECT id, status, result FROM pending_writes "
             "WHERE user_id = :uid AND id = ANY(:ids) FOR UPDATE"),
        {"uid": user_id, "ids": [uuid.UUID(i) for i in write_ids]})).all()
    found = {str(r.id): card_state(r.status, (r.result or {}).get("body")) for r in rows}
    return {i: found.get(i, "closed") for i in write_ids}


async def mark_cards(conn: AsyncConnection, user_id: int,
                     marks: list[tuple[str, str, str]]) -> None:
    """Set held entries' cards, as (trace_id, write_id, state), in the turns that showed
    them. A turn whose display isn't saved yet takes the state when it is."""
    by_turn: dict[str, dict[str, str]] = {}
    for trace_id, write_id, state in marks:
        by_turn.setdefault(trace_id, {})[write_id] = state
    for trace_id, states in by_turn.items():
        row = (await conn.execute(
            text("SELECT id, display FROM conversation_messages WHERE user_id = :uid "
                 "AND trace_id = :trace AND role = 'assistant' AND display IS NOT NULL "
                 "FOR UPDATE"), {"uid": user_id, "trace": trace_id})).one_or_none()
        if row is None:
            continue
        display = [{**e, "data": {**e["data"], "state": states[e["data"]["write_id"]]}}
                   if e["event"] == "pending_write" and e["data"].get("write_id") in states
                   else e for e in row.display]
        await conn.execute(
            text("UPDATE conversation_messages SET display = CAST(:d AS json) WHERE id = :id"),
            {"d": _json(display), "id": row.id})


def _json(value: Any) -> str:
    return json.dumps(value, default=str)
