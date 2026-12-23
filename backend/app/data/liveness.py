"""A process's death, known by a signal, not by time passing (R24, E097).

    live = get_liveness()
    key = await live.key()                  # this process's key; a request carries it
    with live.changes(trace_id) as changed:  # set when the request's events change
        await changed.wait()
    await live.death(worker_key)            # returns when that process's lock is released

Each process holds `pg_advisory_lock(NS, key)` on a connection of its own, `key` from the
`worker_keys` sequence (never random or the pid: both can repeat). Postgres releases the lock
the moment that connection closes, however the process ends: that release is the death. The
same connection LISTENs for `holos_stream`: an append NOTIFYs the trace in its transaction,
so a follower wakes on a new event instead of polling. If the connection is lost while the
process lives (a network fault, a Postgres restart), its lock is gone too: every job of that
key is ended (`on_lost`), followers are woken to read again, and a new key is taken on the
next request, never in a loop.

A follower in another process waits for a worker's death on one connection per worker, in
`pg_advisory_lock_shared(NS, key)`: Postgres grants it when the worker's exclusive lock is
released. Shared, so the follower never looks like the worker (`ALIVE` asks for the exclusive
lock). A host that vanishes without closing is noticed by TCP keepalive (clock:
db_keepalive).
"""

import asyncio
import contextvars
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import psycopg

log = logging.getLogger(__name__)

NS = 24_2401  # the advisory-lock namespace of worker keys (any fixed int4)
CHANNEL = "holos_stream"
KEY_TRIES = 100  # keys held by other processes passed over before giving up

# The key of the worker a job runs under, for the writes that must not land after its death
# (save_turn): a worker called dead must not write (a partition's double save, E097 #1)
WORKER_KEY: contextvars.ContextVar[int | None] = contextvars.ContextVar("worker_key",
                                                                        default=None)


def alive_sql(key: str) -> str:
    """SQL true while the worker with key `key` (an SQL expression) holds its lock: the
    exclusive two-int advisory lock in this database (objsubid 2)."""
    return (
        "EXISTS (SELECT 1 FROM pg_locks l WHERE l.locktype = 'advisory' "
        "AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
        f"AND l.classid::bigint = {NS} AND l.objid::bigint = {key} AND l.objsubid = 2 "
        "AND l.mode = 'ExclusiveLock' AND l.granted)")


# Server side (a host that vanished: about 10 + 5 x 3 s) and client side, so each end learns
# of a silent peer; tcp_user_timeout covers a connection with unacknowledged data, where
# keepalive never starts (clock: db_keepalive, E097 #1)
KEEPALIVE_OPTIONS = ("-c tcp_keepalives_idle=10 -c tcp_keepalives_interval=5 "
                     "-c tcp_keepalives_count=3 -c tcp_user_timeout=25000")
KEEPALIVE_ARGS: dict[str, Any] = {"keepalives": 1, "keepalives_idle": 10,  # clock: db_keepalive
                                  "keepalives_interval": 5, "keepalives_count": 3,
                                  "tcp_user_timeout": 25000}
# The lock and death-wait connections wait for ever by design: no statement or lock limit
# clock: db_statement; clock: db_lock
_WAITING = f"-c statement_timeout=0 -c lock_timeout=0 {KEEPALIVE_OPTIONS}"


class WorkerLost(Exception):
    """This process's lock is gone: its jobs must stop and write nothing more."""


class Liveness:
    def __init__(self, conninfo: str, connect_timeout: float):  # clock: db_connect
        self._conninfo = conninfo
        # clock: db_connect
        self._connect_args = {**KEEPALIVE_ARGS, "connect_timeout": connect_timeout,
                              "options": _WAITING, "autocommit": True}
        self._conn: psycopg.AsyncConnection[Any] | None = None
        self._key: int | None = None
        self._taking = asyncio.Lock()
        self._reader: asyncio.Task[None] | None = None
        self._lost: list[Callable[[int], None]] = []
        self._changes: dict[str, set[asyncio.Event]] = {}
        self._deaths: dict[int, tuple[asyncio.Task[None], list[int]]] = {}

    def on_lost(self, callback: Callable[[int], None]) -> None:
        """Called with the old key when this process's lock is lost."""
        self._lost.append(callback)

    def held(self) -> int | None:
        """This process's key while its lock is held, else None (no connection)."""
        return self._key

    async def key(self) -> int:
        """This process's key, taking a lock (and a new key) if it holds none. Raises the
        connection's error if Postgres can't be reached: the request ends with it at once."""
        async with self._taking:
            if self._key is None:
                await self._take()
            assert self._key is not None
            return self._key

    async def _take(self) -> None:
        conn = await psycopg.AsyncConnection.connect(self._conninfo, **self._connect_args)
        try:
            # A key is new each time; a held one (after a cycle of 2^31 keys) is passed over
            for _ in range(KEY_TRIES):
                key = (await (await conn.execute("SELECT nextval('worker_keys')")).fetchone()
                       or (0,))[0]
                got = await (await conn.execute("SELECT pg_try_advisory_lock(%s, %s)",
                                                (NS, key))).fetchone()
                if got and got[0]:
                    break
            else:
                raise RuntimeError(f"no free worker key in {KEY_TRIES} tries")
            await conn.execute(f"LISTEN {CHANNEL}")
        except BaseException:
            await conn.close()
            raise
        self._conn, self._key = conn, int(key)
        self._reader = asyncio.get_running_loop().create_task(self._read(conn, int(key)))
        log.info("worker lock taken: key=%d", key)

    async def _read(self, conn: psycopg.AsyncConnection[Any], key: int) -> None:
        """NOTIFYs, until the connection closes: then the lock is gone with it."""
        try:
            async for note in conn.notifies():  # ends: the lock's connection closes
                for changed in self._changes.get(note.payload, ()):
                    changed.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("worker lock lost: key=%d cause=%s", key, type(exc).__name__)
        finally:
            if self._key == key:
                self._key, self._conn = None, None
                for changed in (c for cs in self._changes.values() for c in cs):
                    changed.set()  # read again: a notify may have been lost with it
                for callback in self._lost:
                    callback(key)
            if not conn.closed:
                await conn.close()

    @contextmanager
    def changes(self, trace_id: str) -> Iterator[asyncio.Event]:
        """An event set when the request's saved events change, or when notifies may have
        been missed (the connection was lost). Clear it before reading."""
        changed = asyncio.Event()
        self._changes.setdefault(trace_id, set()).add(changed)
        try:
            yield changed
        finally:
            waiting = self._changes.get(trace_id, set())
            waiting.discard(changed)
            if not waiting:
                self._changes.pop(trace_id, None)

    async def death(self, worker_key: int) -> None:
        """Returns when the worker's lock is released (at once if it already was). One
        waiting connection per worker, shared by its followers; the last to leave closes it."""
        entry = self._deaths.get(worker_key)
        if entry is None:
            task = asyncio.get_running_loop().create_task(self._wait_death(worker_key))
            entry = self._deaths[worker_key] = (task, [0])
        task, users = entry
        users[0] += 1
        try:
            await asyncio.shield(task)
        finally:
            users[0] -= 1
            if users[0] == 0 and self._deaths.get(worker_key) is entry:
                del self._deaths[worker_key]
                task.cancel()  # a follow that ended first: its waiting lock request goes

    async def _wait_death(self, worker_key: int) -> None:
        async with await psycopg.AsyncConnection.connect(self._conninfo,
                                                         **self._connect_args) as conn:
            await conn.execute("SELECT pg_advisory_lock_shared(%s, %s)", (NS, worker_key))
        # Closing the connection released the shared lock it was granted

    async def close(self) -> None:
        """At shutdown, after the jobs drained: not a loss, so no job is ended by it."""
        self._key = None
        for task, _ in list(self._deaths.values()):
            task.cancel()
        self._deaths.clear()
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):
                pass
        if self._conn is not None and not self._conn.closed:
            await self._conn.close()
        self._conn = self._key = self._reader = None


_liveness: tuple[asyncio.AbstractEventLoop, Liveness] | None = None


def get_liveness() -> Liveness:
    """The process's Liveness; one per event loop, since its connection belongs to one (a
    server has one loop; each test has its own)."""
    global _liveness
    loop = asyncio.get_running_loop()
    if _liveness is None or _liveness[0] is not loop:
        from app.data.engine import CONNECT_TIMEOUT_S, database_url
        url = database_url().replace("postgresql+psycopg://", "postgresql://", 1)
        _liveness = (loop, Liveness(url, CONNECT_TIMEOUT_S))
    return _liveness[1]
