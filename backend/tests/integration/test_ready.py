"""GET /ready (R10; owner, 28 Nov 2026, Part E #81): 200 when the database answers; 503
db_unreachable at once when it refuses; 503 db_not_responding when it's reached but says
nothing, after READY_TIMEOUT_S, which no error would ever end on its own."""

import asyncio
import socket
import time

import httpx
import pytest_asyncio
from sqlalchemy import event

from app import main
from app.config.limits import READY_TIMEOUT_S
from app.data.engine import get_async_engine, make_async_engine


async def _get_ready(engine):
    main.app.dependency_overrides[get_async_engine] = lambda: engine
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                     base_url="http://test") as client:
            began = time.perf_counter()
            response = await client.get("/ready")
            return response, time.perf_counter() - began
    finally:
        main.app.dependency_overrides.pop(get_async_engine, None)


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]  # closed again when the block ends: nothing listens


@pytest_asyncio.fixture
async def silent_port():
    """A server that takes the connection and never says a word: a frozen database, or a
    network that drops the replies."""
    held = []

    async def hold(reader, writer):
        held.append(writer)
        await asyncio.sleep(3600)  # clock: test_slow_peer

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    for w in held:
        w.close()
    server.close()


async def test_ready_when_the_database_answers(async_engine):
    """Ready means a query ran, not only that a connection opened: a database can take a
    login and still not run anything."""
    ran = []

    def seen(conn, cursor, statement, *args):
        ran.append(statement)

    event.listen(async_engine.sync_engine, "before_cursor_execute", seen)
    try:
        response, _ = await _get_ready(async_engine)
    finally:
        event.remove(async_engine.sync_engine, "before_cursor_execute", seen)
    assert (response.status_code, response.json()) == (200, {"status": "ready"})
    assert "SELECT 1" in ran


async def test_unreachable_at_once_when_the_database_refuses():
    engine = make_async_engine(f"postgresql://u:p@127.0.0.1:{_closed_port()}/x")
    try:
        response, took = await _get_ready(engine)
    finally:
        await engine.dispose()
    assert response.status_code == 503
    assert response.json()["code"] == "db_unreachable"
    assert took < READY_TIMEOUT_S  # an answer came: no waiting for the limit


async def test_not_responding_after_the_limit_when_nothing_comes_back(silent_port):
    engine = make_async_engine(f"postgresql://u:p@127.0.0.1:{silent_port}/x")
    try:
        response, took = await _get_ready(engine)
    finally:
        await engine.dispose()
    assert response.status_code == 503
    assert response.json() == {"code": "db_not_responding",
                               "message": "The database didn't answer in time."}
    assert READY_TIMEOUT_S <= took < READY_TIMEOUT_S + 1.5  # the limit, not the 5 s connect timeout
