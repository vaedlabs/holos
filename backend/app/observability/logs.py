"""The app's log set-up, done once at start-up (R10, R14).

Every line carries its request ID and trace ID (`-` when there is none), so a line found from a
response's `x-request-id` leads to the rest of that request and, for a chat turn, to its trace.
`LOG_FORMAT=text` writes one readable line; `json`, one object per line for a host that
collects logs.

No secret reaches a log (owner, 28 Nov 2026: "I don't want any key leaks"; D072):
- the libraries that can log request details at debug (headers, signed requests) stay at
  WARNING whatever LOG_LEVEL says;
- each finished line has every secret value in Settings replaced with `***`: the backstop for
  a key copied into a variable and logged, or one inside a library's error message;
- the app logs no header, cookie or CSRF token, and access lines carry the route's pattern, not
  the path (an invite's token is in its path).
Nor does a log carry what a person wrote, their health details, email or IP (the trace rule):
held by the tests, as the code logs none of them.
"""

import json
import logging
from datetime import UTC, datetime

from app.config.settings import Settings
from app.observability.request_id import REQUEST_ID, TRACE_ID

TEXT = "[%(asctime)s] %(levelname)s %(name)s rid=%(request_id)s trace=%(trace_id)s - %(message)s"
DATEFMT = "%Y-%m-%d %H:%M:%S"
QUIET = ("openai", "httpx", "httpcore", "botocore", "boto3", "s3transfer", "urllib3", "tavily")
MASK = "***"
MIN_SECRET = 8  # shorter values would mask ordinary words; every real secret is longer


class Ids(logging.Filter):
    """Puts the request's and the trace's IDs on each record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = REQUEST_ID.get()
        record.trace_id = TRACE_ID.get()
        return True


def secret_values(settings: Settings) -> list[str]:
    """Every secret Settings holds, as it could appear in text, longest first."""
    values = [settings.openai_api_key, settings.tavily_api_key, settings.turnstile_secret,
              settings.turnstile_interactive_secret,
              settings.session_secret.decode("utf-8", "ignore"),
              settings.ip_salt_secret.decode("utf-8", "ignore")]
    if settings.object_store:
        values += [settings.object_store.key, settings.object_store.secret]
    url = settings.database_url
    if "://" in url and "@" in url:
        credentials = url.split("://", 1)[1].rsplit("@", 1)[0]
        if ":" in credentials:
            values.append(credentials.split(":", 1)[1])  # the password
    found = {v for v in values if v and len(v) >= MIN_SECRET}
    return sorted(found, key=len, reverse=True)


def _masked(text: str, secrets: list[str]) -> str:
    for value in secrets:
        if value in text:
            text = text.replace(value, MASK)
    return text


class TextFormatter(logging.Formatter):
    def __init__(self, secrets: list[str]):
        super().__init__(TEXT, DATEFMT)
        self.secrets = secrets

    def format(self, record: logging.LogRecord) -> str:
        return _masked(super().format(record), self.secrets)


class JsonFormatter(logging.Formatter):
    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = secrets

    def format(self, record: logging.LogRecord) -> str:
        line = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            # Masked before encoding: JSON would escape a quote or backslash inside a secret
            "message": _masked(record.getMessage(), self.secrets),
            "request_id": getattr(record, "request_id", "-"),
            "trace_id": getattr(record, "trace_id", "-"),
        }
        if record.exc_info:
            line["exc"] = _masked(self.formatException(record.exc_info), self.secrets)
        return json.dumps(line, ensure_ascii=False)


def setup_logging(settings: Settings) -> None:
    """One handler on the root logger for the app and uvicorn alike; called by the lifespan."""
    secrets = secret_values(settings)
    handler = logging.StreamHandler()
    handler.addFilter(Ids())
    handler.setFormatter(JsonFormatter(secrets) if settings.log_format == "json"
                         else TextFormatter(secrets))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(settings.log_level)
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)
    # Uvicorn's own lines go through the same handler; its access line is replaced by
    # app.access, which carries the request ID and the route's pattern instead of the path
    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
