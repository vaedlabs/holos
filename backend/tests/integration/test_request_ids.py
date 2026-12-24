"""Request IDs (R14): one on every response, a 500 and the chat's stream included; the same on
every log line the request writes, with the chat turn's trace ID beside it; two requests at once
keep their own; and no log line carries what the person wrote, their health details or email,
or an invite's token (the trace rule; D072)."""

import asyncio
import logging

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.data.state_store import StateStore
from app.middleware.error_handler import register_error_handlers
from app.observability.logs import Ids
from app.observability.request_id import HEADER, RequestId
from app.providers import BadRequest

from .test_admission import guest
from .test_chat import (
    Models,
    _app,
    _events,
    _payload,
    _physical,
    _post,
    _route,
    _settled,
    requests_finish,  # noqa: F401  (autouse)
    settings,
)

app_log = logging.getLogger("app.test_request_ids")


@pytest_asyncio.fixture
async def store(async_engine):
    return StateStore(async_engine)


@pytest.fixture
def cap(caplog):
    """The app's records, each with the IDs the app's handler would add; read `cap.records`
    in the test itself (pytest gives each phase its own list)."""
    caplog.handler.addFilter(Ids())
    caplog.set_level(logging.DEBUG)
    return caplog


def small_app() -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/ok")
    async def ok():
        app_log.info("ok route")
        return {"ok": True}

    @app.get("/missing")
    async def missing():
        raise HTTPException(status_code=404)

    @app.get("/boom")
    async def boom():
        app_log.info("about to fail")
        raise RuntimeError("boom")

    @app.get("/invites/{token}")
    async def invite(token: str):
        return {"seen": True}

    @app.get("/slow/{n}")
    async def slow(n: int):
        app_log.info("before %d", n)
        await asyncio.sleep(0.05)  # clock: test_slow_peer
        app_log.info("after %d", n)
        return {"n": n}

    app.add_middleware(RequestId, settings=settings)
    return app


def test_every_response_has_an_id_and_its_log_lines_carry_it(cap):
    client = TestClient(small_app(), raise_server_exceptions=False)
    for path, status in (("/ok", 200), ("/missing", 404), ("/boom", 500)):
        response = client.get(path)
        assert response.status_code == status
        rid = response.headers.get(HEADER)
        assert rid and len(rid) == 32, path
        mine = [r for r in cap.records if r.request_id == rid]
        assert mine, f"no log line for {path}"
        assert any(r.name == "app.access" and f" {status} " in r.getMessage() for r in mine)
    assert len({r.request_id for r in cap.records if r.name == "app.access"}) == 3


def test_the_500_line_and_its_traceback_share_the_response_id(cap):
    response = TestClient(small_app(), raise_server_exceptions=False).get("/boom")
    rid = response.headers[HEADER]
    unhandled = [r for r in cap.records if r.getMessage().startswith("Unhandled exception")]
    assert unhandled and unhandled[0].request_id == rid
    assert unhandled[0].exc_info


async def test_two_requests_at_once_keep_their_own_ids(cap):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=small_app()),
                                 base_url="http://test") as client:
        one, two = await asyncio.gather(client.get("/slow/1"), client.get("/slow/2"))
    for response, n in ((one, 1), (two, 2)):
        rid = response.headers[HEADER]
        lines = {r.getMessage() for r in cap.records
                 if r.request_id == rid and r.name == app_log.name}
        assert lines == {f"before {n}", f"after {n}"}
    assert one.headers[HEADER] != two.headers[HEADER]


def test_an_access_line_has_the_route_not_the_path(cap):
    TestClient(small_app()).get("/invites/SECRET-INVITE-TOKEN")
    access = [r.getMessage() for r in cap.records if r.name == "app.access"]
    assert access and "/invites/{token}" in access[-1]
    # The test client's own request line (httpx) has the path; in the app, httpx stays at
    # WARNING (test_logs.py), so only the app's lines are checked here
    assert not any("SECRET-INVITE-TOKEN" in r.getMessage() for r in cap.records
                   if not r.name.startswith("httpx"))


def _chat_app(store, async_engine, models):
    app = _app(store, async_engine, models)
    app.add_middleware(RequestId, settings=settings)
    return app


async def test_the_chat_stream_and_its_worker_carry_the_ids(store, async_engine, cap):
    """The header is on the stream's first bytes; the worker's lines (a coach that fails)
    carry the turn's trace and the request ID the stream was opened with."""
    models = Models(router=[_route("physical")],
                    physical=[BadRequest("no", "openai"), BadRequest("no", "openai")])
    response = await _post(_chat_app(store, async_engine, models), await guest(store), _payload())
    await _settled()
    rid = response.headers[HEADER]
    trace = _events(response)[0][1]["trace_id"]
    worker_lines = [r for r in cap.records if r.trace_id == trace]
    assert worker_lines, "no log line named the turn's trace"
    assert {r.request_id for r in worker_lines} == {rid}


async def test_no_log_line_carries_the_message_health_details_or_email(store, async_engine,
                                                                     cap):
    models = Models(router=[_route("physical")], physical=[_physical("glute_bridge")])
    said = "I have a knee ligament injury and type 2 diabetes, mail me at ravi.k@example.com"
    await _post(_chat_app(store, async_engine, models), await guest(store), _payload(said))
    await _settled()
    text = "\n".join(r.getMessage() for r in cap.records)
    for part in ("knee ligament", "diabetes", "ravi.k@example.com", said):
        assert part not in text
    assert cap.records  # the turn did write lines
