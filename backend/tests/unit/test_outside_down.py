"""The photo store, Tavily and Turnstile killed mid-request, through their real clients and
a real socket (R24 C). A refused or closed connection is the degradation at once (every
limit an hour: no clock may end it); only a silent host waits, on its register clock
(photo_store, web_search, turnstile), shrunk here."""

import asyncio
import socket
from types import SimpleNamespace

import httpx
import pytest

from app.agents.tools import web_search as ws
from app.orchestration import sessions
from app.routers.errors import ApiError
from app.storage import images

pytestmark = pytest.mark.unit

HOUR = 3600.0
SHORT = 0.2  # clock: test_scaled_limit


class StandIn:
    """A host that takes the request's headers, then closes ("closes") or says nothing
    ("silent")."""

    def __init__(self, mode: str):
        self.mode, self.connections = mode, 0
        self._held: list[asyncio.StreamWriter] = []

    async def __aenter__(self) -> "StandIn":
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *_) -> None:
        for writer in self._held:
            writer.close()
        self._server.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        await reader.readuntil(b"\r\n\r\n")
        if self.mode == "silent":
            self._held.append(writer)
        else:
            writer.close()


def _refusing() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


# --- Tavily: the coach answers without search ---


async def _search(url: str) -> list | None:
    from tavily import AsyncTavilyClient

    service = ws.WebSearch(AsyncTavilyClient(api_key="tvly-test", api_base_url=url), None)
    return await service._fetch("protein in dal", SimpleNamespace(search_keys=[]))


async def test_search_refused_is_unavailable_at_once(monkeypatch):
    monkeypatch.setattr(ws, "TIMEOUT_SECONDS", HOUR)
    assert await _search(_refusing()) is None


@pytest.mark.parametrize("mode", ["closes", "silent"])
async def test_search_closed_or_silent_is_unavailable(monkeypatch, mode):
    monkeypatch.setattr(ws, "TIMEOUT_SECONDS", HOUR if mode == "closes" else SHORT)
    async with StandIn(mode) as host:
        assert await _search(host.url) is None
    assert host.connections == 1


# --- Turnstile: sign-in fails closed, 503 turnstile_unavailable ---


async def _verify(url: str, monkeypatch) -> None:
    monkeypatch.setattr(sessions, "SITEVERIFY_URL", f"{url}/siteverify")
    async with httpx.AsyncClient(timeout=None) as client:  # as dependencies.py builds it
        with pytest.raises(ApiError) as raised:
            await sessions.Turnstile(client).verify("token", "secret", "203.0.113.9")
    assert (raised.value.status, raised.value.code) == (503, "turnstile_unavailable")


async def test_turnstile_refused_fails_closed_at_once(monkeypatch):
    monkeypatch.setattr(sessions, "TURNSTILE_TIMEOUT_S", HOUR)
    await _verify(_refusing(), monkeypatch)


@pytest.mark.parametrize("mode", ["closes", "silent"])
async def test_turnstile_closed_or_silent_fails_closed(monkeypatch, mode):
    monkeypatch.setattr(sessions, "TURNSTILE_TIMEOUT_S", HOUR if mode == "closes" else SHORT)
    async with StandIn(mode) as host:
        await _verify(host.url, monkeypatch)
    assert host.connections == 1


# --- The photo store: the turn keeps its answer, without the photo ---


async def _put(url: str, monkeypatch, limit: float) -> None:
    monkeypatch.setattr(images, "S3_CONNECT_TIMEOUT_S", limit)
    monkeypatch.setattr(images, "S3_READ_TIMEOUT_S", limit)
    client = images.s3_client(SimpleNamespace(url=url, key="k", secret="s", region="auto"))
    from botocore.exceptions import BotoCoreError

    with pytest.raises(BotoCoreError):
        await images.S3ImageStore(client, "photos").put("users/1/" + "a" * 32 + ".jpg", b"x")


async def test_photo_store_refused_is_an_error_at_once(monkeypatch):
    await _put(_refusing(), monkeypatch, HOUR)


@pytest.mark.parametrize("mode", ["closes", "silent"])
async def test_photo_store_closed_or_silent_is_an_error_after_one_retry_at_once(monkeypatch,
                                                                               mode):
    async with StandIn(mode) as host:
        await _put(host.url, monkeypatch, HOUR if mode == "closes" else SHORT)
    assert host.connections == 2  # boto3 retries none; ours goes at once



class _Stop(Exception):
    pass


def test_an_upload_waits_for_no_go_ahead():
    """botocore's Expect: 100-continue waits 1 s for a silent store (found in R24)."""
    client = images.s3_client(SimpleNamespace(url="http://127.0.0.1:9", key="k", secret="s",
                                              region="auto"))
    sent: list[dict] = []

    def stop(request, **_):  # the headers as they would go; nothing is sent
        sent.append(dict(request.headers))
        raise _Stop

    client.meta.events.register("before-send.s3", stop)
    with pytest.raises(_Stop):
        client.put_object(Bucket="photos", Key="users/1/x.jpg", Body=b"x")
    assert "Expect" not in sent[0]


@pytest.mark.parametrize(("status", "calls"), [(503, 2), (429, 2), (403, 1), (404, 1)])
async def test_only_the_stores_own_failure_is_retried(status, calls):
    from botocore.exceptions import ClientError

    tried = []

    class Client:
        def put_object(self, **params):
            tried.append(params)
            raise ClientError({"Error": {"Code": str(status)},
                               "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject")

    with pytest.raises(ClientError):
        await images.S3ImageStore(Client(), "photos").put("users/1/" + "a" * 32 + ".jpg", b"x")
    assert len(tried) == calls
