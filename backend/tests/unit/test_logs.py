"""The log set-up (R14): every line has its IDs, JSON lines parse, the noisy libraries stay
quiet at DEBUG, and no secret survives into a line (owner, 28 Nov 2026: "I don't want any key
leaks"; D072)."""

import json
import logging
from types import SimpleNamespace

import pytest

from app.config.settings import ObjectStore, Settings
from app.observability import logs
from app.observability.request_id import REQUEST_ID, TRACE_ID, request_id_for

SECRETS = {"openai_api_key": "sk-OPENAI-SECRET-VALUE", "tavily_api_key": "tvly-TAVILY-SECRET",
           "turnstile_secret": "TURNSTILE-SECRET-1",
           "turnstile_interactive_secret": "TURNSTILE-SECRET-2",
           "session_secret": b"SESSION-SECRET-" + b"s" * 30,
           "ip_salt_secret": b"SALT-SECRET-" + b"i" * 30,
           "database_url": "postgresql://holos:DB-PASSWORD-VALUE@localhost:5432/holos"}


def settings(**changes) -> Settings:
    return Settings(app_origin="http://localhost:3000", api_origin="http://localhost:8000",
                    trusted_proxy="none", environment="test",
                    object_store=ObjectStore("https://s3", "photos", "STORE-KEY-VALUE",
                                             "STORE-SECRET-VALUE"),
                    **{**SECRETS, **changes})


def record(message, *args, exc=None) -> logging.LogRecord:
    rec = logging.LogRecord("app.test", logging.ERROR, __file__, 1, message, args, exc)
    logs.Ids().filter(rec)
    return rec


def test_every_secret_value_is_known_to_the_mask():
    values = logs.secret_values(settings())
    for v in ("sk-OPENAI-SECRET-VALUE", "tvly-TAVILY-SECRET", "TURNSTILE-SECRET-1",
              "TURNSTILE-SECRET-2", "DB-PASSWORD-VALUE", "STORE-KEY-VALUE", "STORE-SECRET-VALUE"):
        assert v in values
    assert any(v.startswith("SESSION-SECRET-") for v in values)
    assert any(v.startswith("SALT-SECRET-") for v in values)


@pytest.mark.parametrize("formatter", [logs.TextFormatter, logs.JsonFormatter])
def test_no_secret_survives_into_a_line(formatter):
    """A key in the message, in its arguments and in a traceback: all masked."""
    values = logs.secret_values(settings())
    fmt = formatter(values)
    try:
        raise RuntimeError("connect failed: postgresql://holos:DB-PASSWORD-VALUE@localhost")
    except RuntimeError:
        import sys
        exc = sys.exc_info()
    line = fmt.format(record("calling with %s and key=sk-OPENAI-SECRET-VALUE", "tvly-TAVILY-SECRET",
                             exc=exc))
    for v in values:
        assert v not in line
    assert line.count(logs.MASK) >= 3


def test_a_text_line_carries_both_ids():
    REQUEST_ID.set("req123")
    TRACE_ID.set("tr456")
    line = logs.TextFormatter([]).format(record("hello"))
    assert "rid=req123 trace=tr456 - hello" in line


def test_a_json_line_parses_with_its_ids():
    REQUEST_ID.set("req123")
    TRACE_ID.set("-")
    line = json.loads(logs.JsonFormatter([]).format(record("hello %s", "there")))
    assert line["message"] == "hello there"
    assert (line["request_id"], line["trace_id"], line["level"]) == ("req123", "-", "ERROR")
    assert set(line) == {"ts", "level", "logger", "message", "request_id", "trace_id"}


def test_the_noisy_libraries_stay_quiet_at_debug():
    root, before = logging.getLogger(), list(logging.getLogger().handlers)
    try:
        logs.setup_logging(settings(log_level="DEBUG"))
        assert root.level == logging.DEBUG
        for name in logs.QUIET:
            assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING, name
        assert logging.getLogger("uvicorn.access").disabled
    finally:
        root.handlers = before
        logging.getLogger("uvicorn.access").disabled = False


@pytest.mark.parametrize(("proxy", "ray", "expected"), [
    ("cloudflare", "8a3f2c1b9d4e5f67-BOM", "8a3f2c1b9d4e5f67-BOM"),
    ("cloudflare", "anything-a-client-sends", None),
    ("none", "8a3f2c1b9d4e5f67-BOM", None),
])
def test_cf_ray_is_the_id_only_behind_cloudflare(proxy, ray, expected):
    scope = {"headers": [(b"cf-ray", ray.encode())]}
    rid = request_id_for(scope, SimpleNamespace(trusted_proxy=proxy))
    if expected:
        assert rid == expected
    else:
        assert rid != ray and len(rid) == 32
