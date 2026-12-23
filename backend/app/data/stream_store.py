"""Saved stream events, so a dropped connection can pick up where it left off (Plan C.5,
C.11, Part E #34).

    store = StreamStore(engine)
    await store.append(trace_id, [(seq, "item", data), ...])   # before sending
    await store.append(trace_id, [(seq, "done", data)], final=True)
    request = await store.find(principal_key, client_request_id)
    events = await store.after(trace_id, seq)

The work belongs to the request, not the connection. A request carries its worker's key
(`worker_key`, data/liveness.py): while that worker's lock is held and the request deadline
(and its grace) hasn't passed, the request is held; after either, whoever reconnects ends it
(`interrupted` for a dead worker, `unavailable` past the deadline), by a signal or the
promise, never a heartbeat's age (R24, E097). A terminal event and `finished_at` are written
in one transaction, and an append to a finished request saves nothing: a worker that was
called dead learns so from its next append and stops. Every change NOTIFYs the trace, so a
follower wakes on it.

Every operation is one short transaction on the database clock, like the StateStore.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.types import JSON, Integer, String

from app.config import limits, speeds
from app.data.liveness import CHANNEL, alive_sql

EVENTS_KEPT = timedelta(minutes=10)  # they hold health advice (clock: data_rules)
REQUESTS_KEPT = timedelta(days=1)  # clock: data_rules

Event = tuple[int, str, dict[str, Any]]  # seq, event name, data


def held_s() -> float:
    """How long a request is held at most: the request deadline and its grace (clock:
    request_deadline)."""
    return limits.REQUEST_DEADLINE_S + speeds.DEADLINE_GRACE_S


class RequestEnded(Exception):
    """The request already has a terminal event: this worker must stop."""


@dataclass(frozen=True)
class RequestState:
    trace_id: str
    finished: bool


@dataclass(frozen=True)
class Holder:
    """An open request's worker, as a follower needs it."""

    finished: bool
    worker_key: int | None
    alive: bool  # its worker's lock is held
    seconds_left: float  # until the request deadline and its grace


async def _notify(conn: AsyncConnection, trace_id: str) -> None:
    # Sent when the transaction commits, so a follower woken by it reads what was written
    await conn.execute(text("SELECT pg_notify(:channel, :trace)"),
                       {"channel": CHANNEL, "trace": trace_id})


class StreamStore:
    def __init__(self, engine: AsyncEngine):
        self._engine = engine

    async def append(self, trace_id: str, events: list[Event], final: bool = False) -> None:
        """Save events in order; `final`: the last is terminal and ends the request.
        Raises RequestEnded if the request already ended (or was never claimed)."""
        if not events:
            return
        rows = [{"trace": trace_id, "seq": seq, "event": name, "data": data}
                for seq, name, data in events]
        insert = text(
            "INSERT INTO stream_events (trace_id, seq, event, data) "
            "VALUES (:trace, :seq, :event, :data) ON CONFLICT DO NOTHING"
        ).bindparams(bindparam("data", type_=JSON))
        async with self._engine.begin() as conn:
            # Lock the request so an `interrupted` can't land between the check and the
            # insert
            open_ = await conn.execute(
                text("SELECT 1 FROM chat_requests WHERE trace_id = :trace "
                     "AND finished_at IS NULL FOR UPDATE"), {"trace": trace_id})
            if open_.one_or_none() is None:
                raise RequestEnded(trace_id)
            for row in rows:
                saved = await conn.execute(insert, row)
                if saved.rowcount != 1:
                    raise RequestEnded(trace_id)  # that seq is taken: someone else ended it
            if final:
                await conn.execute(
                    text("UPDATE chat_requests SET finished_at = now() "
                         "WHERE trace_id = :trace"), {"trace": trace_id})
            await _notify(conn, trace_id)

    async def find(self, principal_key: str, client_request_id: uuid.UUID
                   ) -> RequestState | None:
        """The caller's own request, or None (someone else's looks like none)."""
        async with self._engine.connect() as conn:
            row = (await conn.execute(
                text("SELECT trace_id, finished_at IS NOT NULL FROM chat_requests "
                     "WHERE principal_key = :key AND client_request_id = :rid"),
                {"key": principal_key, "rid": client_request_id},
            )).one_or_none()
        return RequestState(*row) if row is not None else None

    async def holder(self, trace_id: str) -> Holder | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(  # clock: request_deadline
                text("SELECT finished_at IS NOT NULL, worker_key, "
                     f"{alive_sql('worker_key')}, "
                     "extract(epoch FROM created_at + make_interval(secs => :held) "
                     "- clock_timestamp()) FROM chat_requests WHERE trace_id = :t"),
                {"t": trace_id, "held": held_s()})).one_or_none()
        if row is None:
            return None
        return Holder(row[0], row[1], bool(row[2]), float(row[3]))

    async def finished(self, trace_id: str) -> bool:
        async with self._engine.connect() as conn:
            return bool((await conn.execute(
                text("SELECT finished_at IS NOT NULL FROM chat_requests WHERE trace_id = :t"),
                {"t": trace_id})).scalar_one_or_none())

    async def after(self, trace_id: str, seq: int) -> list[Event]:
        async with self._engine.connect() as conn:
            rows = (await conn.execute(
                text("SELECT seq, event, data FROM stream_events "
                     "WHERE trace_id = :trace AND seq > :seq ORDER BY seq"
                     ).columns(seq=Integer, event=String, data=JSON),
                {"trace": trace_id, "seq": seq},
            )).all()
        return [(s, e, d) for s, e, d in rows]

    async def interrupt(self, trace_id: str, data: dict[str, Any],
                        past_deadline: dict[str, Any]) -> Event | None:
        """End a request no one will finish with `error`, saved after its last event:
        `data` if its worker's lock is gone, `past_deadline` if the request deadline and its
        grace passed (a worker frozen but alive, E097 #2). None if it is held or ended
        (nothing is written then)."""
        async with self._engine.begin() as conn:
            row = (await conn.execute(  # clock: request_deadline
                text("SELECT created_at + make_interval(secs => :held) <= clock_timestamp() "
                     "FROM chat_requests WHERE trace_id = :trace AND finished_at IS NULL "
                     f"AND (NOT {alive_sql('worker_key')} OR worker_key IS NULL "
                     "OR created_at + make_interval(secs => :held) <= clock_timestamp()) "
                     "FOR UPDATE"),
                {"trace": trace_id, "held": held_s()})).one_or_none()
            if row is None:
                return None
            if row[0]:
                data = past_deadline
            last = (await conn.execute(
                text("SELECT coalesce(max(seq), -1) FROM stream_events WHERE trace_id = :t"),
                {"t": trace_id})).scalar_one()
            event: Event = (last + 1, "error", {"seq": last + 1, **data})
            await conn.execute(
                text("INSERT INTO stream_events (trace_id, seq, event, data) "
                     "VALUES (:trace, :seq, 'error', :data)").bindparams(
                    bindparam("data", type_=JSON)),
                {"trace": trace_id, "seq": event[0], "data": event[2]})
            await conn.execute(
                text("UPDATE chat_requests SET finished_at = now() WHERE trace_id = :trace"),
                {"trace": trace_id})
            await _notify(conn, trace_id)
        return event

    async def end(self, trace_id: str, tail: list[Event]) -> bool:
        """End a request whose job broke, with the events its live stream was ended with: a
        reconnect gets the same, now (R22). Some may be
        saved already (the save the job broke in). False if it had ended."""
        insert = text(
            "INSERT INTO stream_events (trace_id, seq, event, data) "
            "VALUES (:trace, :seq, :event, :data) ON CONFLICT DO NOTHING"
        ).bindparams(bindparam("data", type_=JSON))
        async with self._engine.begin() as conn:
            open_ = await conn.execute(
                text("SELECT 1 FROM chat_requests WHERE trace_id = :trace "
                     "AND finished_at IS NULL FOR UPDATE"), {"trace": trace_id})
            if open_.one_or_none() is None:
                return False
            for seq, name, data in tail:
                await conn.execute(insert, {"trace": trace_id, "seq": seq, "event": name,
                                            "data": data})
            await conn.execute(
                text("UPDATE chat_requests SET finished_at = now() WHERE trace_id = :trace"),
                {"trace": trace_id})
            await _notify(conn, trace_id)
        return True

    async def purge(self) -> tuple[int, int]:
        """For the 2-minute job (C.19): events after 10 minutes, requests after a day."""
        async with self._engine.begin() as conn:
            events = await conn.execute(
                text("DELETE FROM stream_events WHERE created_at < now() - :kept"),
                {"kept": EVENTS_KEPT})
            requests = await conn.execute(
                text("DELETE FROM chat_requests WHERE created_at < now() - :kept"),
                {"kept": REQUESTS_KEPT})
        return events.rowcount, requests.rowcount
