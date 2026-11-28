"""A request ID on every response and every log line, and the trace ID beside it (R14).

The ID is sent back in `x-request-id` (owner, 28 Nov 2026: in the header only, not in error
bodies, Part E #81), so a person or a host's dashboard can quote it, and the logs are searched
by it: header → log lines → for a chat turn, the trace. Behind Cloudflare it's the `cf-ray`
header, which Cloudflare's own logs carry too; elsewhere a random one.

`RequestId` is a pure ASGI middleware: Starlette's `BaseHTTPMiddleware` would buffer the chat's
event stream. It's added last in `main.py`, so it runs first and every line inside it has the ID.
The context variable isn't reset when the request ends: the 500 handler runs outside the
middleware (L36) and reads it to put the header on that response too; each request runs in a
task of its own, so nothing carries over to the next.
"""

import logging
import re
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config.settings import Settings

REQUEST_ID: ContextVar[str] = ContextVar("request_id", default="-")
TRACE_ID: ContextVar[str] = ContextVar("trace_id", default="-")
HEADER = "x-request-id"
# A cf-ray is hex, a dash and a data-centre code; anything else from a header is not trusted
_CF_RAY = re.compile(r"[0-9a-f]{16}-[A-Z]{3}")

access = logging.getLogger("app.access")


def new_request_id() -> str:
    return uuid.uuid4().hex


def request_id_for(scope: Scope, settings: Settings) -> str:
    """`cf-ray` only when Cloudflare is the trusted proxy and the header reads as one."""
    if settings.trusted_proxy == "cloudflare":
        for name, value in scope.get("headers", []):
            if name == b"cf-ray":
                ray = value.decode("latin-1")
                if _CF_RAY.fullmatch(ray):
                    return ray
    return new_request_id()


class RequestId:
    def __init__(self, app: ASGIApp, settings: Callable[[], Settings]):
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rid = request_id_for(scope, self.settings())
        REQUEST_ID.set(rid)
        TRACE_ID.set("-")
        began = time.perf_counter()
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)[HEADER] = rid
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            # The route's pattern, not the path: an invite's token never reaches a log
            route = scope.get("route")
            path = getattr(route, "path", None) or "(no route)"
            access.info("%s %s %d %.0fms", scope["method"], path, status,
                        (time.perf_counter() - began) * 1000)
