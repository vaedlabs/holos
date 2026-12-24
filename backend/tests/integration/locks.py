"""Locks a test can see without waiting. Postgres tells no one that a session began waiting
on a lock, so a test doesn't wait for that: it asks, with NOWAIT, whether Holos holds the
row (Postgres answers at once), or acts once Holos has sent a statement."""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from app.data.engine import psycopg_url

from .conftest import TEST_URL

Matches = Callable[[str, Any], bool]


@contextmanager
def sent(engine, matches: Matches) -> Iterator[asyncio.Queue]:
    """A queue that gets each statement `engine` sends for which `matches(sql, params)`."""
    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    target = engine.sync_engine

    def seen(conn, cursor, sql, params, *args):
        if matches(sql, params):
            loop.call_soon_threadsafe(queue.put_nowait, sql)

    event.listen(target, "before_cursor_execute", seen)
    try:
        yield queue
    finally:
        event.remove(target, "before_cursor_execute", seen)


@contextmanager
def held_after(engine, matches: Matches, probe: str, params: dict) -> Iterator[list[str]]:
    """After the statement `matches` picks, at that transaction's next statement or its
    commit, another connection runs `probe` (a SELECT ... FOR UPDATE NOWAIT): "held" if
    Holos's transaction holds the row then, "free" if not. Run in the hook: the
    transaction waits on the probe's one answer, which Postgres gives at once."""
    answers: list[str] = []
    marked: set[int] = set()
    other = create_engine(psycopg_url(TEST_URL))
    target = engine.sync_engine

    def ask(conn) -> None:
        if id(conn.connection.dbapi_connection) not in marked or answers:
            return
        try:
            with other.begin() as probing:
                probing.execute(text(probe), params)
            answers.append("free")
        except OperationalError as error:
            if getattr(error.orig, "sqlstate", None) != "55P03":  # lock_not_available
                raise
            answers.append("held")

    def statement(conn, cursor, sql, params_, *args):
        ask(conn)
        if matches(sql, params_):
            marked.add(id(conn.connection.dbapi_connection))

    event.listen(target, "before_cursor_execute", statement)
    event.listen(target, "commit", ask)
    try:
        yield answers
    finally:
        event.remove(target, "before_cursor_execute", statement)
        event.remove(target, "commit", ask)
        other.dispose()
