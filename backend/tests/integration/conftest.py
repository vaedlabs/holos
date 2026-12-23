"""Integration tests run against TEST_DATABASE_URL, never the dev database (Plan A.3)."""

import asyncio
import os
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.config import Config
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from alembic import command
from app.data.engine import make_async_engine, psycopg_url
from app.observability import background
from app.orchestration import worker

load_dotenv()

BACKEND = Path(__file__).resolve().parents[2]
BASE_URL = os.getenv("TEST_DATABASE_URL")
# Each xdist worker (gw0, gw1…) its own database, so one worker's TRUNCATE, advisory locks
# and connections never meet another's (R19); without xdist, the database itself
WORKER = os.getenv("PYTEST_XDIST_WORKER")
TEST_URL = (make_url(BASE_URL).set(database=f"{make_url(BASE_URL).database}_{WORKER}")
            .render_as_string(False) if BASE_URL and WORKER else BASE_URL)


HERE = Path(__file__).parent
# Without the test database the run stops, here and in CI alike: skipped, these tests
# would let a renamed or deleted setting pass with a green tick (R3). Leaving them out is
# asked for by name; a later -m replaces pytest.ini's, so it keeps paid and load out too
MISSING = (
    "{n} integration tests need TEST_DATABASE_URL, and it is not set.\n"
    "To run them: on your machine, set it in backend/.env (the line is in "
    "backend/.env.example); in CI, the backend job in .github/workflows/ci.yml sets it "
    "under env:, next to the postgres service: put the line back, or match its name to "
    "backend/.env.example.\n"
    'To leave them out on purpose: pytest -m "not integration and not paid and not load"'
)


def _integration(item) -> bool:
    return HERE in Path(item.fspath).parents


@pytest.hookimpl(tryfirst=True)  # before -m deselects by this marker
def pytest_collection_modifyitems(items):
    for item in items:
        if _integration(item):
            item.add_marker(pytest.mark.integration)


def pytest_collection_finish(session):
    """After -m: stop only when integration tests are still in the run."""
    n = sum(1 for item in session.items if _integration(item))
    if TEST_URL or not n:
        return
    if os.getenv("GITHUB_ACTIONS") == "true":  # the fix, on the run's summary page
        out = session.config.get_terminal_writer()
        out.line()  # GitHub reads the notice only at the start of a line, not after "collecting"
        out.line("::error title=Database tests can't run::"
                 + MISSING.format(n=n).replace("\n", "%0A"))
    raise pytest.UsageError(MISSING.format(n=n))


def _guard(url: str) -> None:
    """Refuse to run against the database the app uses."""
    dev = os.getenv("DATABASE_URL")
    if dev and make_url(psycopg_url(dev)).database == make_url(psycopg_url(url)).database:
        raise RuntimeError("TEST_DATABASE_URL must not point at the DATABASE_URL database")


def alembic(action: str, revision: str) -> None:
    """Run an Alembic command against the test database."""
    cfg = Config()  # no ini file, so env.py leaves logging alone
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    cfg.attributes["url"] = TEST_URL
    getattr(command, action)(cfg, revision)


@pytest.fixture(scope="session", autouse=True)
def no_dev_database():
    """A route a test leaves on the app's own database connection uses the test database, never
    the dev one: a CRUD route called through a helper that redirects only the async pool once
    read the dev database (found in R16, 29 Nov 2026)."""
    from app.data import engine as module

    _guard(TEST_URL)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "database_url", lambda: psycopg_url(TEST_URL))
        for cached in (module.get_sync_engine, module.get_async_engine,
                       module.get_sync_sessionmaker):
            cached.cache_clear()
        yield
    # Its pooled connections closed, not left to garbage collection at exit
    if module.get_sync_engine.cache_info().currsize:
        module.get_sync_engine().dispose()
    for cached in (module.get_sync_engine, module.get_async_engine, module.get_sync_sessionmaker):
        cached.cache_clear()


def _create_worker_database() -> None:
    """The worker's database, from the test database's server, if it isn't there yet."""
    name = make_url(TEST_URL).database
    base = create_engine(psycopg_url(BASE_URL), isolation_level="AUTOCOMMIT")
    try:
        with base.connect() as conn:
            if not conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"),
                                {"n": name}).scalar():
                conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        base.dispose()


@pytest.fixture(scope="session")
def engine():
    _guard(TEST_URL)
    if WORKER:
        _create_worker_database()
    eng = create_engine(psycopg_url(TEST_URL))
    yield eng
    eng.dispose()


def reset_schema(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))


@pytest.fixture(scope="session")
def migrated(engine):
    """A test database at head, built once per run."""
    reset_schema(engine)
    alembic("upgrade", "head")
    return engine


@pytest.fixture
def clean(migrated):
    """Empty every table after the test."""
    yield migrated
    with migrated.begin() as conn:
        tables = conn.execute(text(
            "SELECT string_agg(quote_ident(tablename), ', ') FROM pg_tables "
            "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
        )).scalar()
        # Another run on this database, or a leaked transaction, fails here instead of
        # hanging the run
        conn.execute(text("SET LOCAL lock_timeout = '60s'"))  # clock: test_scaled_limit
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest_asyncio.fixture
async def async_engine(clean):
    eng = make_async_engine(TEST_URL)
    yield eng
    await _finish_background_work()
    await eng.dispose()


async def _finish_background_work() -> None:
    """A chat request or trace write still running when the test's loop closes would hold
    its transaction open, and `clean`'s TRUNCATE (which blocks the loop) would wait for it
    forever. Requests first: they record their traces as they end."""
    loop = asyncio.get_running_loop()
    for tasks in (worker._running, background._pending):
        if mine := {t for t in tasks if t.get_loop() is loop}:
            await asyncio.wait(mine)  # each ends by its own end; a hang stops the run (R22)


@pytest_asyncio.fixture
async def other(async_engine):
    """A worker in another process holding its lock; `await other.die()` ends it (R24)."""
    from .workers import OtherProcess

    process = await OtherProcess.start(async_engine)
    yield process
    await process.die()
