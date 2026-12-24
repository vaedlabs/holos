"""OpenAI killed mid-request, through the real SDK and a real socket (R24 C): a refused or
closed connection is an error at once; only a silent one waits, on the header wait or the
gap rule (register: model_headers_wait, model_gap). Never OpenAI itself."""

import asyncio
import json
import socket
import time

import httpx
import pytest

from app.agents.schemas import MentalReply
from app.config.speeds import Speed
from app.providers import (
    AccountFailure,
    Breakers,
    CallPlan,
    FairScheduler,
    GenerateOptions,
    ProviderStalled,
    ProviderUnavailable,
    ResilientProvider,
    Route,
    Turn,
)
from app.providers.openai import OpenAIProvider
from app.providers.resilient import CHECK_TOKENS

pytestmark = pytest.mark.unit

# No backup call: each case is one call and its one retry
NO_BACKUP = Speed(p50=0.05, p90=1.0, p95=0.15, p99=0.3, first_p90=3600.0)
CREATED = {"type": "response.created", "sequence_number": 0,
           "response": {"id": "r", "object": "response", "created_at": 0,
                        "status": "in_progress", "model": "m", "output": [],
                        "parallel_tool_calls": True, "tool_choice": "auto", "tools": []}}
DELTA = {"type": "response.output_text.delta", "sequence_number": 1, "item_id": "i",
         "output_index": 0, "content_index": 0, "delta": '{"kind": "ans', "logprobs": []}


def _event(e: dict) -> bytes:
    return f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode()


# The account refused: a bad key, and no credit (OpenAI's own codes)
REFUSALS = {"account": (b"401 Unauthorized", "invalid_api_key"),
            "credit": (b"429 Too Many Requests", "insufficient_quota")}


class OpenAIStandIn:
    """A socket server in the SDK's place; `mode` says how it fails."""

    def __init__(self, mode: str):
        self.mode, self.connections = mode, 0
        self.bodies: list[dict] = []  # each request's JSON, as the SDK sent it
        self._held: list[asyncio.StreamWriter] = []

    async def __aenter__(self) -> "OpenAIStandIn":
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_) -> None:
        for writer in self._held:
            writer.close()
        self._server.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(int(line.split(b":")[1]) for line in head.split(b"\r\n")
                      if line.lower().startswith(b"content-length"))
        self.bodies.append(json.loads(await reader.readexactly(length)))
        if self.mode == "silent":  # took the request, says nothing
            self._held.append(writer)
            return
        if self.mode in REFUSALS:
            status, code = REFUSALS[self.mode]
            body = json.dumps({"error": {"message": "refused", "type": code, "code": code}})
            writer.write(b"HTTP/1.1 %s\r\ncontent-type: application/json\r\n"
                         b"x-request-id: req_x\r\ncontent-length: %d\r\n\r\n%s"
                         % (status, len(body), body.encode()))
            await writer.drain()
            writer.close()
            return
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
                     b"x-request-id: req_x\r\nconnection: close\r\n\r\n")
        writer.write(_event(CREATED) + _event(DELTA))
        await writer.drain()
        if self.mode == "quiet":  # answered, started writing, then nothing
            self._held.append(writer)
            return
        writer.close()  # "closes": the host dies mid-reply


def _provider(port: int | None, monkeypatch, *, wait: float = 3600.0,
              unchecked: bool = False) -> tuple[ResilientProvider, Breakers]:
    """Large limits unless a case is about them: a refused or closed call must not wait on
    one (if it did, pytest's hang guard would end the test)."""
    if port is None:  # a port nothing listens on: refused
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
    openai = OpenAIProvider("test-key", http_client=httpx.AsyncClient(timeout=None))
    breakers = Breakers()
    breakers["openai"].unchecked = unchecked
    rp = ResilientProvider(Route(openai, GenerateOptions(model="m", max_output_tokens=50)),
                           None, breakers, scheduler=FairScheduler({"openai": 4}, global_slots=4),
                           stall_first_s=wait, stall_gap_s=wait)
    return rp, breakers


async def _ask(rp: ResilientProvider):
    # clock: test_scaled_limit
    plan = CallPlan(deadline=time.monotonic() + 3600, speed=NO_BACKUP, principal="p")
    return await rp.generate([Turn("user", "hi")], plan=plan, schema=MentalReply)


async def test_a_refused_connection_is_an_error_at_once(monkeypatch):
    rp, breakers = _provider(None, monkeypatch)
    with pytest.raises(ProviderUnavailable):
        await _ask(rp)
    assert breakers["openai"].bad_in_a_row == 2  # the call and its retry, sent at once


async def test_a_host_that_dies_mid_reply_is_an_error_at_once(monkeypatch):
    async with OpenAIStandIn("closes") as server:
        rp, _ = _provider(server.port, monkeypatch)
        with pytest.raises(ProviderUnavailable):
            await _ask(rp)
    assert server.connections == 2  # retried once, at once


async def test_a_rejected_key_is_not_retried_and_opens_the_breaker(monkeypatch):
    async with OpenAIStandIn("account") as server:
        rp, breakers = _provider(server.port, monkeypatch)
        with pytest.raises(AccountFailure):
            await _ask(rp)
    assert server.connections == 1 and breakers["openai"].account


async def test_a_host_that_never_answers_ends_on_the_header_wait(monkeypatch):
    async with OpenAIStandIn("silent") as server:
        rp, _ = _provider(server.port, monkeypatch, wait=0.2)  # clock: test_scaled_limit
        with pytest.raises(ProviderStalled) as caught:
            await _ask(rp)
    assert caught.value.cause == "no_headers" and server.connections == 2


async def test_a_host_that_goes_quiet_mid_reply_ends_on_the_gap(monkeypatch):
    async with OpenAIStandIn("quiet") as server:
        rp, _ = _provider(server.port, monkeypatch, wait=0.2)  # clock: test_scaled_limit
        with pytest.raises(ProviderStalled) as caught:
            await _ask(rp)
    assert caught.value.cause == "output_stopped" and server.connections == 2


@pytest.mark.parametrize("mode", list(REFUSALS))
async def test_the_first_request_since_startup_finds_a_refused_account_at_once(monkeypatch,
                                                                              mode):
    """The account check (R24 step 5.8): its one minimal call is refused, and that is the
    person's error; the coach's own call is never sent."""
    async with OpenAIStandIn(mode) as server:
        rp, breakers = _provider(server.port, monkeypatch, unchecked=True)
        with pytest.raises(AccountFailure):
            await _ask(rp)
    assert server.connections == 1 and breakers["openai"].account
    assert server.bodies[0]["max_output_tokens"] == CHECK_TOKENS  # the check, not the coach
