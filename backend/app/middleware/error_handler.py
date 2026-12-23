"""One error body for every route: `{code, message}` (C.2, `routers/errors.py`), plus
`details` on a 422 (Part E #57) and `fields`, each body field's reason in words, for a
form to show under that field (Part E #73). No body carries an exception's text; the
log does.

    HTTPException (Starlette's 404 and 405 too)  → its status, a code for the status
    RequestValidationError                        → 422 bad_request with the field list
    database refused, timed out or pool full      → 503 server_busy, Retry-After (#55)
    anything else                                 → 500 server_error
"""

import logging
from collections.abc import Sequence
from http import HTTPStatus
from typing import Any

from fastapi import Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)
DATABASE_RETRY_AFTER_S = 5  # clock: retry_after_hints

CODES = {400: "bad_request", 401: "no_session", 403: "forbidden", 404: "not_found",
         405: "method_not_allowed", 409: "conflict", 410: "expired", 413: "too_large",
         415: "unsupported_media", 429: "too_many_requests", 503: "server_busy"}


def register_error_handlers(app) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        level = logging.ERROR if exc.status_code >= 500 else logging.WARNING
        logger.log(level, "HTTP %d on %s %s: %s", exc.status_code, request.method,
                   request.url.path, exc.detail)
        message = exc.detail if isinstance(exc.detail, str) else _phrase(exc.status_code)
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": CODES.get(exc.status_code, "error"), "message": message},
            headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        # A custom validator's error carries the exception object: encode it as text, or
        # the handler itself fails into a CORS-less 500 (Part E #16)
        details = jsonable_encoder(exc.errors(), custom_encoder={BaseException: str})
        logger.warning("Validation error on %s %s: %s", request.method, request.url.path,
                       details)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"code": "bad_request", "message": "Some of what was sent isn't valid.",
                     "details": details, "fields": field_reasons(exc.errors())})

    async def database_unavailable(request: Request, exc: Exception):
        """The database refused, timed out or has no free connection (failure library,
        Part E #55): a moment's wait, not a bug. Handled inside the middleware, so CORS
        and the security headers are on the response."""
        logger.error("database unavailable on %s %s: %s", request.method, request.url.path,
                     type(exc).__name__)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"code": "server_busy", "message": "Holos is busy right now. "
                     "Please try again in a few seconds."},
            headers={"Retry-After": str(DATABASE_RETRY_AFTER_S)})

    for error in (OperationalError, InterfaceError, PoolTimeout):
        app.add_exception_handler(error, database_unavailable)

    @app.exception_handler(Exception)
    async def general_exception_handler(request: Request, exc: Exception):
        logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
        # Starlette runs this handler outside every add_middleware layer, so the
        # security headers, CORS (for the app's origin) and the request ID are added here
        from app.config.settings import get_settings
        from app.middleware.headers import HEADERS
        from app.observability.request_id import HEADER, REQUEST_ID

        headers = dict(HEADERS) | {HEADER: REQUEST_ID.get()}
        origin = request.headers.get("origin")
        if origin and origin == get_settings().app_origin:
            headers.update({"Access-Control-Allow-Origin": origin,
                            "Access-Control-Allow-Credentials": "true", "Vary": "Origin"})
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"code": "server_error",
                     "message": "Something went wrong. Please try again."},
            headers=headers)


def field_reasons(errors: Sequence[Any]) -> dict[str, str]:
    """A body field's first error in a few words ("not a valid address"), for the error
    types the forms meet; any other error leaves the field out and the general message
    stands. Live, 25 Nov 2026 (D064): "Some of what was sent isn't valid" named no field,
    and pydantic's own words are long ("The part after the @-sign is a special-use...")."""
    reasons: dict[str, str] = {}
    for error in errors:
        loc: Sequence[Any] = error.get("loc") or ()
        kind, ctx = error.get("type"), error.get("ctx") or {}
        if len(loc) != 2 or loc[0] != "body" or not isinstance(loc[1], str):
            continue
        if kind == "missing" or (kind == "string_too_short" and ctx.get("min_length") == 1):
            reason = "required"
        elif kind == "string_too_short":
            reason = f"at least {ctx.get('min_length')} characters"
        elif kind == "string_too_long":
            reason = f"at most {ctx.get('max_length')} characters"
        elif kind == "value_error" and "email address" in str(error.get("msg", "")):
            reason = "not a valid address"
        else:
            continue
        reasons.setdefault(loc[1], reason)
    return reasons


def _phrase(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase + "."
    except ValueError:
        return "Something went wrong."
