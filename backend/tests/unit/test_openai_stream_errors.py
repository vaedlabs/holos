"""OpenAIProvider maps errors that arrive inside a stream (Part E #35). Live, 29 Oct 2026:
an `error` event mid-stream came out of the SDK as a bare openai.APIError and escaped
unmapped, so the request crashed instead of being retried. Every result and error
carries OpenAI's request ID (Part E #39)."""

import json

import httpx
import pytest

from app.agents.schemas import MentalReply
from app.providers import (
    AccountFailure,
    BadRequest,
    GenerateOptions,
    ProviderUnavailable,
    RateLimited,
    Turn,
)
from app.providers.openai import OpenAIProvider

pytestmark = pytest.mark.unit


def _sse(*events: dict) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _provider(body: bytes, status: int = 200) -> OpenAIProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        kind = "text/event-stream" if status == 200 else "application/json"
        return httpx.Response(status, content=body,
                              headers={"content-type": kind, "x-request-id": "req_abc"})
    return OpenAIProvider("test-key", http_client=httpx.AsyncClient(
        transport=httpx.MockTransport(handler)))


async def _generate(provider, progress=None, opened=None):
    return await provider.generate([Turn("user", "hi")],
                                   options=GenerateOptions(model="m", max_output_tokens=50),
                                   schema=MentalReply, progress=progress, opened=opened)


CREATED = {"type": "response.created", "sequence_number": 0,
           "response": {"id": "r", "object": "response", "created_at": 0,
                        "status": "in_progress", "model": "m", "output": [],
                        "parallel_tool_calls": True, "tool_choice": "auto", "tools": []}}


async def test_an_error_event_mid_stream_is_retryable():
    body = _sse({"type": "response.created", "sequence_number": 0,
                 "response": {"id": "r", "object": "response", "created_at": 0,
                              "status": "in_progress", "model": "m", "output": [],
                              "parallel_tool_calls": True, "tool_choice": "auto", "tools": []}},
                # As OpenAI sends it: the SDK raises a bare APIError for a nested "error"
                {"type": "error", "sequence_number": 1,
                 "error": {"type": "server_error", "code": "server_error",
                           "message": "An error occurred while processing your request."}})
    events = []
    with pytest.raises(ProviderUnavailable) as caught:
        await _generate(_provider(body), events.append)
    assert caught.value.retryable and events[:1] == [False]
    assert caught.value.request_id == "req_abc"


async def test_a_stream_that_ends_without_a_reply_is_retryable():
    with pytest.raises(ProviderUnavailable, match="ended without a reply"):
        await _generate(_provider(b""))


async def test_the_request_id_is_reported_when_the_headers_arrive():
    opened = []
    with pytest.raises(ProviderUnavailable) as caught:
        await _generate(_provider(_sse(CREATED)), opened=opened.append)
    assert opened == ["req_abc"] and caught.value.request_id == "req_abc"


async def test_a_refused_call_carries_its_request_id_and_status():
    body = json.dumps({"error": {"message": "bad", "type": "invalid_request_error"}}).encode()
    with pytest.raises(BadRequest) as caught:
        await _generate(_provider(body, status=400))
    assert caught.value.request_id == "req_abc" and caught.value.status == 400
    assert caught.value.cause == "bad_request"


# --- The account, not the request (failure library, Part E #55) ---


def _error(code: str, message: str, kind: str) -> bytes:
    return json.dumps({"error": {"message": message, "type": kind, "code": code}}).encode()


@pytest.mark.parametrize(("status", "body"), [
    (401, _error("invalid_api_key", "Incorrect API key provided", "invalid_request_error")),
    (403, _error("unsupported_country_region_territory", "Not supported", "request_forbidden")),
    (429, _error("insufficient_quota", "You exceeded your current quota", "insufficient_quota")),
])
async def test_a_rejected_key_or_no_credit_is_an_account_failure(status, body):
    with pytest.raises(AccountFailure) as caught:
        await _generate(_provider(body, status))
    assert (caught.value.status, caught.value.retryable, caught.value.cause) == (
        status, False, "account")


async def test_a_plain_rate_limit_is_still_retried():
    body = _error("rate_limit_exceeded", "Rate limit reached", "requests")
    with pytest.raises(RateLimited) as caught:
        await _generate(_provider(body, 429))
    assert caught.value.retryable


async def test_running_out_of_credit_mid_stream_is_an_account_failure():
    """Live, 11 Nov 2026: the stream began, then an `error` event said the credit was
    gone; it was retried as an outage, and nobody was told (Part E #55, #59)."""
    body = _sse(CREATED, {"type": "error", "sequence_number": 1, "error": {
        "type": "insufficient_quota", "code": "credit_balance_exhausted",
        "message": "You have no credits remaining. Add credits to continue using the API."}})
    with pytest.raises(AccountFailure) as caught:
        await _generate(_provider(body))
    assert caught.value.cause == "account"


@pytest.mark.parametrize(("code", "error"), [("server_error", ProviderUnavailable),
                                             ("insufficient_quota", AccountFailure)])
async def test_a_failed_response_event_is_mapped_like_an_error_event(code, error):
    """`response.failed` comes out of the SDK as an event, not an exception: the stream
    loop maps it itself, with the same out-of-credit check."""
    failed = {"type": "response.failed", "sequence_number": 1, "response": {
        **CREATED["response"], "status": "failed",
        "error": {"code": code, "message": "The model failed to respond."}}}
    with pytest.raises(error, match="response.failed") as caught:
        await _generate(_provider(_sse(CREATED, failed)))
    assert caught.value.request_id == "req_abc"
    assert caught.value.retryable == (error is ProviderUnavailable)


async def test_every_call_passes_its_own_connect_limit_and_no_other():
    """R24, E097 #6: the SDK's hidden 600 s never applies, and nothing but the connect
    limit ends a call at the HTTP layer (the ResilientProvider's rules do the rest)."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, content=_sse(CREATED), headers={
            "content-type": "text/event-stream"})

    provider = OpenAIProvider("test-key", http_client=httpx.AsyncClient(
        transport=httpx.MockTransport(handler)))
    with pytest.raises(ProviderUnavailable):  # the stream ends without a reply
        await _generate(provider)
    assert seen == [{"connect": 5.0, "read": None, "write": None, "pool": None}]
