"""The app's environment, read in one place (Plan B.3, C.6; R10).

Read once at startup. A missing or weak value fails loudly here, not on the
first request. This module is the only one in `app/` that reads the
environment (a test holds it to that), so a new setting is validated once and
every reader gets the same value; `alembic/env.py` reads DATABASE_URL itself,
so migrations run without the app's other secrets.
"""

import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Literal

from dotenv import load_dotenv

TrustedProxy = Literal["cloudflare", "host", "none"]
LogFormat = Literal["text", "json"]
LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")
OBJECT_STORE_PARTS = ("OBJECT_STORE_BUCKET", "OBJECT_STORE_KEY", "OBJECT_STORE_SECRET")
MIN_SECRET_BYTES = 32


class SettingsError(RuntimeError):
    pass


def _hidden():
    """A secret kept out of the object's repr: printed, logged or shown in a failed test's
    diff, Settings would otherwise write every key and password in full."""
    return field(repr=False)


@dataclass(frozen=True)
class ObjectStore:
    """An S3-compatible store for meal photos (B.3); unset, photos stay in a local folder."""

    url: str
    bucket: str
    key: str = _hidden()
    secret: str = _hidden()
    region: str = "auto"


@dataclass(frozen=True)
class Settings:
    session_secret: bytes = _hidden()
    ip_salt_secret: bytes = _hidden()
    app_origin: str
    api_origin: str
    trusted_proxy: TrustedProxy
    turnstile_secret: str = _hidden()
    turnstile_interactive_secret: str = _hidden()
    environment: str
    database_url: str = _hidden()  # carries the database password
    openai_api_key: str = _hidden()
    tavily_billing_day: int = 1  # day of the month Tavily's credits reset (C.12 month)
    # Unset: web search is off, coaches answer without it
    tavily_api_key: str | None = field(default=None, repr=False)
    object_store: ObjectStore | None = None
    log_level: str = "INFO"
    log_format: LogFormat = "text"  # json for a host that collects logs (R14)

    @property
    def web_search_on(self) -> bool:
        """What a log line may say about the Tavily key: whether there is one."""
        return self.tavily_api_key is not None

    @property
    def secure_cookies(self) -> bool:
        """`Secure` cookies and the `__Host-` prefix need https; local dev runs on http."""
        return self.api_origin.startswith("https://")

    @property
    def session_cookie(self) -> str:
        return "__Host-holos_session" if self.secure_cookies else "holos_session"


def _secret(name: str) -> bytes:
    value = os.getenv(name, "").encode()
    if len(value) < MIN_SECRET_BYTES:
        raise SettingsError(f"{name} must be at least {MIN_SECRET_BYTES} bytes")
    return value


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SettingsError(f"{name} is not set")
    return value


def _origin(name: str) -> str:
    value = _required(name).rstrip("/")
    if not value.startswith(("http://", "https://")) or value.count("/") != 2:
        raise SettingsError(f"{name} must be a scheme and host, like https://app.example.com")
    return value


def _object_store() -> ObjectStore | None:
    url = os.getenv("OBJECT_STORE_URL", "").strip()
    if not url:
        return None
    # Half a store would fail on the first photo: name what's missing now
    missing = [name for name in OBJECT_STORE_PARTS if not os.getenv(name, "").strip()]
    if missing:
        raise SettingsError(f"OBJECT_STORE_URL is set, so {', '.join(missing)} must be too")
    return ObjectStore(url=url, bucket=os.environ["OBJECT_STORE_BUCKET"].strip(),
                       key=os.environ["OBJECT_STORE_KEY"].strip(),
                       secret=os.environ["OBJECT_STORE_SECRET"].strip(),
                       region=os.getenv("OBJECT_STORE_REGION", "").strip() or "auto")


def _log_level() -> str:
    level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    if level not in LOG_LEVELS or not isinstance(logging.getLevelName(level), int):
        raise SettingsError(f"LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}")
    return level


def _log_format() -> LogFormat:
    value = os.getenv("LOG_FORMAT", "text").strip().lower()
    if value not in ("text", "json"):
        raise SettingsError("LOG_FORMAT must be text or json")
    return value  # type: ignore[return-value]


def load_settings() -> Settings:
    load_dotenv()
    proxy = os.getenv("TRUSTED_PROXY", "none").strip()
    if proxy not in ("cloudflare", "host", "none"):
        raise SettingsError("TRUSTED_PROXY must be cloudflare, host or none")
    if proxy == "host":
        # The host's own client-IP header is decided with the host (Plan P7.1)
        raise SettingsError("TRUSTED_PROXY=host isn't supported until the host is chosen (P7.1)")
    billing_day = os.getenv("TAVILY_BILLING_DAY", "1").strip()
    if not billing_day.isascii() or not billing_day.isdigit() or not 1 <= int(billing_day) <= 28:
        raise SettingsError("TAVILY_BILLING_DAY must be a day of the month from 1 to 28")
    session_secret, ip_salt = _secret("SESSION_SECRET"), _secret("IP_SALT_SECRET")
    if session_secret == ip_salt:
        raise SettingsError("SESSION_SECRET and IP_SALT_SECRET must be different")
    return Settings(
        session_secret=session_secret,
        ip_salt_secret=ip_salt,
        app_origin=_origin("APP_ORIGIN"),
        api_origin=_origin("API_ORIGIN"),
        trusted_proxy=proxy,
        turnstile_secret=_required("TURNSTILE_SECRET_KEY"),
        turnstile_interactive_secret=_required("TURNSTILE_INTERACTIVE_SECRET_KEY"),
        environment=os.getenv("ENVIRONMENT", "development"),
        database_url=_required("DATABASE_URL"),
        openai_api_key=_required("OPENAI_API_KEY"),
        tavily_billing_day=int(billing_day),
        tavily_api_key=os.getenv("TAVILY_API_KEY", "").strip() or None,
        object_store=_object_store(),
        log_level=_log_level(),
        log_format=_log_format(),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
