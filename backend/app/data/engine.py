"""Async engine for the chat path and sync engine for CRUD, with separate pools (Plan C.1).

Both use psycopg 3. Plain `postgresql://` URLs (and old `postgresql+psycopg2://`
ones) are rewritten to `postgresql+psycopg://`, so an existing .env keeps working.
"""

from dataclasses import dataclass
from functools import lru_cache, partial
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker

from app.config.settings import get_settings
from app.data import liveness, watch

# Pool sizes are not fixed in the plan; these suit one small server (Plan Part E #11).
# A wait for a free connection (R24, E097 #8): the async chat path waits, bounded by
# admission's slots and the request deadline; a plain route fails at once ("Holos is
# busy"), since nothing else would end its wait
ASYNC_POOL = {"pool_size": 10, "max_overflow": 5, "pool_timeout": None}  # clock: db_pool
SYNC_POOL = {"pool_size": 5, "max_overflow": 5, "pool_timeout": 0}  # clock: db_pool
# Without it, a connection to an unreachable database waits for the OS's TCP
# timeout (75 s measured); a refused one fails at once either way
CONNECT_TIMEOUT_S = 5  # clock: db_connect
# Past these, Postgres ends a statement or a lock wait itself, with SQLSTATE 57014 or 55P03,
# and the caller handles that error (R22). They can't end a wait on a Postgres that went
# silent: watch.py does. Values: owner to set
STATEMENT_TIMEOUT_S = 30  # clock: db_statement
LOCK_TIMEOUT_S = 10  # clock: db_lock
# clock: db_client_check
CLIENT_CHECK_S = 10  # how often Postgres checks that a long statement's app is there

_DRIVER_PREFIXES = ("postgresql+psycopg2://", "postgresql+psycopg://", "postgresql://", "postgres://")


def psycopg_url(url: str) -> str:
    """Rewrite a Postgres URL to use the psycopg 3 driver."""
    for prefix in _DRIVER_PREFIXES:
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    raise ValueError("DATABASE_URL must be a PostgreSQL URL")


def database_url() -> str:
    # From Settings, which loads .env and fails at start-up when it's missing (R10)
    return psycopg_url(get_settings().database_url)


@dataclass(frozen=True)
class Work:
    """Who waits for a statement decides what may end it (R22)."""

    long: bool = False

    def options(self) -> str:
        # A long statement whose app died is ended by Postgres, where the server's platform
        # can tell (Linux and macOS); for the rest, the statement limit does
        # clock: db_client_check; clock: db_statement
        first = (f"client_connection_check_interval={CLIENT_CHECK_S * 1000}" if self.long
                 else f"statement_timeout={int(STATEMENT_TIMEOUT_S * 1000)}")
        return (f"-c {first} -c lock_timeout={int(LOCK_TIMEOUT_S * 1000)} "  # clock: db_lock
                f"{liveness.KEEPALIVE_OPTIONS}")

    def limit_s(self) -> float | None:
        """Past its own limit and the time a silence takes to show, a statement a person
        waits for is lost even if its backend looks at work (one frozen backend)."""
        return None if self.long else STATEMENT_TIMEOUT_S + watch.ASK_S * watch.MISSES


INTERACTIVE = Work()
# For one statement that may take minutes, outside a chat turn: ended only when the database
# is lost or a lock isn't given, never for taking long. It is all or nothing: a crash starts
# it again
LONG = Work(long=True)


def _connect_args(work: Work) -> dict[str, Any]:
    return {"connect_timeout": CONNECT_TIMEOUT_S, "options": work.options(),  # clock: db_connect
            **liveness.KEEPALIVE_ARGS}


def _watched(conn: Any, work: Work, args: tuple, kwargs: dict[str, Any]) -> Any:
    conn.watcher = watch.watcher_for(args, kwargs)
    conn.limit_s = work.limit_s()
    return conn


async def _connect_async(work: Work, *args: Any, **kwargs: Any) -> watch.WatchedAsyncConnection:
    conn = await watch.WatchedAsyncConnection.connect(*args, **kwargs)
    return _watched(conn, work, args, kwargs)


def make_async_engine(url: str, work: Work = INTERACTIVE) -> AsyncEngine:
    return create_async_engine(
        psycopg_url(url), pool_pre_ping=True, **ASYNC_POOL,
        connect_args={**_connect_args(work), "async_creator_fn": partial(_connect_async, work)})


def make_sync_engine(url: str, work: Work = INTERACTIVE) -> Engine:
    engine = create_engine(psycopg_url(url), pool_pre_ping=True,
                           connect_args=_connect_args(work), **SYNC_POOL)

    @event.listens_for(engine, "do_connect")
    def connect(dialect, record, args, kwargs):
        conn = watch.WatchedConnection.connect(*args, **kwargs)
        return _watched(conn, work, tuple(args), kwargs)

    return engine


@lru_cache(maxsize=1)
def get_async_engine() -> AsyncEngine:
    return make_async_engine(database_url())


@lru_cache(maxsize=1)
def get_sync_engine() -> Engine:
    return make_sync_engine(database_url())


@lru_cache(maxsize=1)
def get_async_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_async_engine(), expire_on_commit=False)


@lru_cache(maxsize=1)
def get_sync_sessionmaker() -> sessionmaker[Session]:
    return sessionmaker(get_sync_engine(), autoflush=False)
