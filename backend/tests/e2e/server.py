"""The browser tests' backend (P5.7): a fresh database and LLM_MODE=fake, with no secret of
the developer's in its process.

    python -m tests.e2e.server --port 8100 --app-origin http://localhost:3100 --invites FILE

Playwright starts it (frontend/playwright.config.js). Before the app starts, it:

1. Takes E2E_DATABASE_URL from the environment (CI) or from that one line of backend/.env.
   No other line of .env is read: it also holds the model, search and store keys.
2. Empties that database and builds it with the migrations. A name that doesn't end in
   `_e2e` is refused, so a mistyped URL can't empty the dev or the test database.
3. Starts again (exec) with only the run's own environment: LLM_MODE=fake, new random session and
   IP-salt secrets, Cloudflare's public Turnstile test keys. Settings then reads no .env
   (a fake run never does) and refuses to start if any outside service's key is set.
4. Writes two single-use invites to FILE (git-ignored), for the account tests.
"""

import argparse
import asyncio
import json
import os
import re
import secrets
import shutil
import sys
from pathlib import Path

from sqlalchemy import create_engine, make_url, text
from sqlalchemy.exc import ProgrammingError

BACKEND = Path(__file__).resolve().parents[2]
NAME = "E2E_DATABASE_URL"
# Cloudflare's always-pass test secret: public, in their Turnstile testing docs (Part D)
TURNSTILE_TEST_SECRET = "1x0000000000000000000000000000000AA"
# What the server process needs from the shell to run at all; nothing else carries over
KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
INVITES = ("account", "saver")  # invite → login → logout; a guest saving to an account


def database_url(env_file: Path = BACKEND / ".env") -> str:
    url = os.getenv(NAME, "").strip()
    if not url and env_file.is_file():
        line = re.compile(rf"^\s*(?:export\s+)?{NAME}\s*=\s*(.*?)\s*$")
        for raw in env_file.read_text().splitlines():
            if found := line.match(raw):
                url = found.group(1).strip("'\"")
                break
    if not url:
        raise SystemExit(f"{NAME} is not set: add it to backend/.env (see .env.example)")
    name = make_url(url).database or ""
    if not name.endswith("_e2e"):
        raise SystemExit(f"{NAME} must name a database ending in _e2e, not {name!r}")
    return url


def environment(url: str, app_origin: str, api_origin: str) -> dict[str, str]:
    env = {k: os.environ[k] for k in KEEP if k in os.environ}
    env.update(
        LLM_MODE="fake", ENVIRONMENT="e2e", DATABASE_URL=url, APP_ORIGIN=app_origin,
        API_ORIGIN=api_origin, TRUSTED_PROXY="none", LOG_LEVEL="WARNING",
        SESSION_SECRET=secrets.token_urlsafe(48), IP_SALT_SECRET=secrets.token_urlsafe(48),
        TURNSTILE_SECRET_KEY=TURNSTILE_TEST_SECRET,
        TURNSTILE_INTERACTIVE_SECRET_KEY=TURNSTILE_TEST_SECRET)
    return env


def reset(url: str) -> None:
    """An empty database at the latest revision; created first if it isn't there."""
    from alembic.config import Config

    from alembic import command
    from app.data.engine import psycopg_url

    target = make_url(psycopg_url(url))
    server = create_engine(target.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with server.connect() as conn:
        there = conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"),
                             {"n": target.database}).scalar()
        if not there:
            try:
                conn.execute(text(f'CREATE DATABASE "{target.database}"'))
            except ProgrammingError:
                raise SystemExit(f"{target.database} doesn't exist and {target.username} may "
                                 f"not create it: as a superuser, run createdb -O "
                                 f"{target.username} {target.database}") from None
        # A run that was killed can leave its connections open, and their locks would hold
        # the DROP below for ever (found in P5.7): end them, and wait at most 10 s
        conn.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                          "WHERE datname = :n AND pid <> pg_backend_pid()"),
                     {"n": target.database})
    server.dispose()
    engine = create_engine(target)
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '10s'"))  # clock: test_scaled_limit
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    cfg = Config()  # no ini file: env.py takes the URL from here and reads no .env
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    cfg.attributes["url"] = url
    command.upgrade(cfg, "head")


async def invites() -> dict[str, str]:
    from app.cli import create_invite
    from app.data.engine import get_async_engine

    made = {name: (await create_invite(f"e2e-{name}"))[0] for name in INVITES}
    await get_async_engine().dispose()
    return made


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m tests.e2e.server")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--app-origin", required=True)
    parser.add_argument("--invites", type=Path, required=True)
    parser.add_argument("--clean", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if not args.clean:
        # The process starts again with only the run's environment: clearing os.environ
        # would leave the shell's own variables in the process's memory, readable with
        # `ps eww` (found in P5.7: a key exported in the shell showed there)
        env = environment(database_url(), args.app_origin, f"http://localhost:{args.port}")
        os.execve(sys.executable, [sys.executable, "-m", "tests.e2e.server", *sys.argv[1:],
                                   "--clean"], env)

    reset(os.environ["DATABASE_URL"])

    from app.storage.images import FAKE_ROOT

    shutil.rmtree(FAKE_ROOT, ignore_errors=True)  # last run's photos: their rows are gone
    made = asyncio.run(invites())
    args.invites.parent.mkdir(parents=True, exist_ok=True)
    args.invites.write_text(json.dumps(made))
    args.invites.chmod(0o600)

    import uvicorn

    uvicorn.run("app.main:app", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
