"""Is the database still there? Asked while a statement waits (R22, Part E #87).

    engine = make_async_engine(url)       # engine.py: every connection is a watched one
    error = lost(exc)                     # DatabaseSilent, ConnectionLost, StatementStuck, or None
    silent(exc)                           # the database didn't answer: stop, don't go on
    stop()                                # shutdown, last

Postgres's own limits can't report that Postgres went silent, and a clock over the whole
statement would also end one that is slow and alive. So once a statement (or a commit, a
rollback, the pool's ping) has waited ASK_S, a thread asks Postgres over a connection of its
own whether that backend still works:

    working, or waiting on a lock      keep waiting, however long
    gone, or idle                      MISSES times in a row: its query or its reply was lost
    no answer                          MISSES times in a row: the database is silent

A refusal (out of connections, starting up) is an answer. A lost wait ends by its connection's
socket closing, so psycopg raises at once and the pool drops the connection. A reply already
in the socket is never cut off: it is our loop that is slow then, not the database. A thread,
not a task, so a busy loop can't hold the asking back, and the sync pool has the same.

It needs the backend's real pid: a transaction pooler between Holos and Postgres hides it, so
check this first if one is ever added (P7.1).
"""

import logging
import os
import select
import socket
import threading
import time
from collections.abc import Callable, Hashable
from typing import Any

import psycopg

log = logging.getLogger(__name__)

# Owner, 3 Dec 2026 (E087)
ASK_S = 5.0  # clock: db_watch
MISSES = 3

_STATES = (b"SELECT pid, state FROM pg_stat_activity WHERE pid = ANY($1::int[])")


class DatabaseSilent(psycopg.OperationalError):
    """The database answered neither the statement nor the asking."""


class ConnectionLost(psycopg.OperationalError):
    """The database answers, but this connection's query or reply was lost."""


class StatementStuck(psycopg.OperationalError):
    """Past the limit of work a person waits for, and Postgres hadn't ended it itself."""


def lost(error: BaseException | None) -> psycopg.OperationalError | None:
    """The watcher's error in what SQLAlchemy raised, or None."""
    while error is not None:  # ends: the cause chain's end
        if isinstance(error, (DatabaseSilent, ConnectionLost, StatementStuck)):
            return error
        error = getattr(error, "orig", None) or error.__cause__
    return None


def silent(error: BaseException | None) -> bool:
    """The database didn't answer, a statement or a new connection: the next would wait too.
    (A statement lost in the pool's ping shows as the new connection that followed it.)"""
    while error is not None:  # ends: the cause chain's end
        if isinstance(error, (DatabaseSilent, psycopg.errors.ConnectionTimeout)):
            return True
        error = getattr(error, "orig", None) or error.__cause__
    return False


class Wait:
    """One connection waiting on the database."""

    __slots__ = ("conn", "limit_s", "since", "idle", "error")

    def __init__(self, conn: psycopg.Connection | psycopg.AsyncConnection,
                 limit_s: float | None):
        self.conn, self.limit_s = conn, limit_s
        self.since = time.monotonic()
        self.idle = 0
        self.error: psycopg.OperationalError | None = None


class Watcher:
    """One per database a process uses; its thread starts with the first connection."""

    def __init__(self, connect: Callable[[], psycopg.Connection]):
        self._connect = connect
        self._conn: psycopg.Connection | None = None
        self._waits: set[Wait] = set()
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._misses = 0
        self.asks = 0
        self._thread = threading.Thread(target=self._run, name="database-watch", daemon=True)
        self._thread.start()

    def add(self, wait: Wait) -> None:
        with self._lock:
            self._waits.add(wait)

    def drop(self, wait: Wait) -> None:
        with self._lock:
            self._waits.discard(wait)

    def stop(self) -> None:
        self._stopped.set()
        self._thread.join(ASK_S)  # it may be mid-ask; a daemon, so never holds the exit

    def _run(self) -> None:
        due = time.monotonic() + ASK_S
        while not self._stopped.wait(max(due - time.monotonic(), 0)):  # ends: stop()'s event
            due = time.monotonic() + ASK_S  # the asking's own time is inside the interval
            try:
                self._look()
            except Exception:  # the guard must not die quietly
                log.exception("database watch failed")
        self._close()

    def _look(self) -> None:
        now = time.monotonic()
        with self._lock:
            waits = [w for w in self._waits if now - w.since >= ASK_S]
        if not waits:
            self._misses = 0
            self._close()  # nothing to ask about: no connection held
            return
        for wait in waits:
            if wait.limit_s is not None and now - wait.since >= wait.limit_s:
                self._cut(wait, StatementStuck(
                    f"statement_stuck: past {wait.limit_s:g} s and not ended by its own limit"))
        try:
            states = self._ask([w.conn.info.backend_pid for w in waits
                                if not w.conn.closed])
        except Exception as error:
            self._close()
            if _refused(error):
                self._misses = 0
                return
            self._misses += 1
            if self._misses >= MISSES:
                for wait in waits:
                    self._cut(wait, DatabaseSilent(  # clock: db_watch
                        f"database_silent: no answer to {MISSES} asks, {ASK_S:g} s apart"))
            return
        self._misses = 0
        for wait in waits:
            if wait.conn.closed:
                continue
            state = states.get(wait.conn.info.backend_pid, "idle")
            wait.idle = wait.idle + 1 if state.startswith("idle") else 0
            if wait.idle >= MISSES:
                self._cut(wait, ConnectionLost(
                    "connection_lost: the database isn't working on this statement"))

    def _ask(self, pids: list[int]) -> dict[int, str]:
        """Each backend's state. Raises if no whole answer comes within ASK_S of asking (a
        connection that had to be opened first has its own limit: on a busy machine opening
        one is slow, and that isn't the database's silence)."""
        self.asks += 1
        if self._conn is None:
            self._conn = self._connect()
        pg = self._conn.pgconn
        pg.send_query_params(_STATES, [("{" + ",".join(map(str, pids)) + "}").encode()])
        pg.flush()
        until = time.monotonic() + ASK_S
        states: dict[int, str] = {}
        while True:  # ends: the query's last result
            while pg.is_busy():  # ends: the answer, or db_watch's limit
                if not _readable(pg.socket, max(until - time.monotonic(), 0)):
                    raise TimeoutError("no answer from the database")
                pg.consume_input()
            result = pg.get_result()
            if result is None:
                return states
            if result.status != psycopg.pq.ExecStatus.TUPLES_OK:
                raise _AnAnswer(result.error_message)
            for row in range(result.ntuples):
                # No state (another role's backend): it is there, which is all we can say
                state = result.get_value(row, 1)
                states[int(result.get_value(row, 0) or 0)] = (state or b"unknown").decode()

    def _cut(self, wait: Wait, error: psycopg.OperationalError) -> None:
        with self._lock:
            if wait not in self._waits or wait.error is not None or wait.conn.closed:
                return
            fd = wait.conn.pgconn.socket
            own = socket.socket(fileno=os.dup(fd))
            try:
                # Still open after the dup: the copy is this connection's socket, not another's
                # that took its number
                if wait.conn.closed or _readable(fd, 0):
                    return
                wait.error = error
                own.shutdown(socket.SHUT_RDWR)
            except OSError:
                log.debug("a lost connection's socket was already closed", exc_info=True)
            finally:
                own.close()
        log.error("database wait ended after %.0f s: %s", time.monotonic() - wait.since, error)

    def _close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()


class _AnAnswer(Exception):
    """The database answered the asking with an error: it isn't silent."""


def _refused(error: Exception) -> bool:
    """The database, or its machine, answered: no to a connection, or an error."""
    return isinstance(error, _AnAnswer) or (
        isinstance(error, psycopg.OperationalError)
        and not isinstance(error, psycopg.errors.ConnectionTimeout))


def _readable(fd: int, timeout_s: float) -> bool:
    poll = select.poll()  # clock: db_watch
    poll.register(fd, select.POLLIN)
    return bool(poll.poll(timeout_s * 1000))  # clock: db_watch


class WatchedAsyncConnection(psycopg.AsyncConnection):
    watcher: Watcher | None = None
    limit_s: float | None = None

    async def wait(self, *args: Any, **kwargs: Any) -> Any:
        if self.watcher is None:
            return await super().wait(*args, **kwargs)
        wait = Wait(self, self.limit_s)
        self.watcher.add(wait)
        try:
            return await super().wait(*args, **kwargs)
        except psycopg.Error as error:
            if wait.error is not None:
                raise wait.error from error
            raise
        finally:
            self.watcher.drop(wait)


class WatchedConnection(psycopg.Connection):
    watcher: Watcher | None = None
    limit_s: float | None = None

    def wait(self, *args: Any, **kwargs: Any) -> Any:
        if self.watcher is None:
            return super().wait(*args, **kwargs)
        wait = Wait(self, self.limit_s)
        self.watcher.add(wait)
        try:
            return super().wait(*args, **kwargs)
        except psycopg.Error as error:
            if wait.error is not None:
                raise wait.error from error
            raise
        finally:
            self.watcher.drop(wait)


_watchers: dict[Hashable, Watcher] = {}
_watchers_lock = threading.Lock()


def watcher_for(args: tuple, kwargs: dict[str, Any]) -> Watcher:
    """The process's watcher for the database these connection arguments name."""
    kwargs = {k: v for k, v in kwargs.items() if k not in ("options", "context")}
    key = (args, tuple(sorted((k, str(v)) for k, v in kwargs.items())))
    with _watchers_lock:
        if key not in _watchers:
            _watchers[key] = Watcher(
                lambda: psycopg.connect(*args, **{**kwargs, "autocommit": True}))
        return _watchers[key]


def stop() -> None:
    with _watchers_lock:
        watchers = list(_watchers.values())
        _watchers.clear()
    for watcher in watchers:
        watcher.stop()
