"""Shared by every test: when a turn is said (Part E #51), Settings read afresh (R10), and
what a hung test reports (R22), and no workers without the test database (R19)."""

import asyncio
import gc
import os
import sys
import threading
import traceback
from datetime import UTC, datetime, timedelta

import pytest
import pytest_timeout
from dotenv import load_dotenv

from app.agents.tools import write
from app.config.settings import get_settings
from app.orchestration import coordinator
from app.orchestration.worker import waiting_at


@pytest.hookimpl(tryfirst=True)  # before xdist's own, which starts the workers
def pytest_cmdline_main(config):
    """Without the test database the run stays in one process, where the integration guard
    stops it with its fix (R3); spread over workers, each crashed on it instead (R19)."""
    load_dotenv()
    if getattr(config.option, "numprocesses", None) and not os.getenv("TEST_DATABASE_URL"):
        config.option.numprocesses = 0


def lunchtime_said() -> datetime:
    """The latest 12:30 UTC that has passed: a turn's time in the tests."""
    now = datetime.now(UTC)
    said = now.replace(hour=12, minute=30, second=0, microsecond=0)
    return said if said <= now else said - timedelta(days=1)  # clock: test_data_time


@pytest.fixture(autouse=True)
def fresh_settings():
    """Settings are read once and cached; a test that changes the environment gets them read
    again, and leaves no changed copy for the next test (R10)."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def lunchtime(monkeypatch) -> datetime:
    """Turns are said at lunchtime (UTC, the zone when none is sent), whatever the time
    the tests run: a meal said outside its usual hours waits for the person to pick its
    time (Part E #51), so the clock mustn't decide what a test sees. Tests of that rule
    give the time themselves."""
    said = lunchtime_said()

    class _Said(datetime):
        @classmethod
        def now(cls, tz=None):
            return said.astimezone(tz) if tz else said.replace(tzinfo=None)

    monkeypatch.setattr(coordinator, "datetime", _Said)
    monkeypatch.setattr(write, "datetime", _Said)
    return said


@pytest.hookimpl(tryfirst=True)
def pytest_timeout_set_timer(item, settings):
    """pytest.ini's `thread` method, which stops a hung test from outside (nothing is
    thrown into running code, so nothing can absorb it), with every pending asyncio task
    and what it waits on: the thread stacks alone show only the loop in `select` (R22)."""
    if settings.method != "thread":
        return None
    _arm(item, settings)
    return True


def _arm(item, settings) -> None:
    timer = threading.Timer(settings.timeout, _hung, (item, settings))
    timer.daemon = True
    item.guard_settings = settings

    def cancel():
        item.guard_cancelled = True
        timer.cancel()
        timer.join()

    item.guard_cancelled = False
    item.cancel_timeout = cancel
    timer.start()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item):
    """pytest-timeout cancels a test's timer when the test fails (so a debugger can open),
    which left the teardown after a failure unguarded: a request still running then hung the
    run for ever. The teardown gets a guard of its own (R22)."""
    if getattr(item, "guard_cancelled", False):
        _arm(item, item.guard_settings)


def _hung(item, settings) -> None:
    """Report, then stop the run. Whatever the report hits, the run is still stopped: a guard
    that dies quietly leaves the hang it was set for (found in R22's own scratch probe)."""
    try:
        # pytest captures at the file descriptors: let go of them first, or a test stopped
        # in its setup keeps this report in the capture
        if capman := item.config.pluginmanager.getplugin("capturemanager"):
            capman.suspend_global_capture(item)
        _report(item, settings, sys.stderr)
        _failures_so_far(item, sys.stderr)
    except BaseException:
        traceback.print_exc(file=sys.__stderr__)
    finally:
        pytest_timeout.timeout_timer(item, settings)  # thread stacks, captured output, exit 1


def _report(item, settings, out) -> None:
    print(f"\n+++ {item.nodeid} still running after {settings.timeout} s: a wait with no "
          "code to end it. Pending asyncio tasks:", file=out)
    loops = [o for o in gc.get_objects()
             if isinstance(o, asyncio.AbstractEventLoop) and o.is_running()]
    for loop in loops:
        for task in _tasks(loop):
            print(f"--- {task.get_name()} waiting at: {waiting_at(task)}", file=out)
    out.flush()


def _failures_so_far(item, out) -> None:
    """pytest prints these at the end, which a stopped run never reaches."""
    reporter = item.config.pluginmanager.getplugin("terminalreporter")
    for kind in ("failed", "error"):
        for report in reporter.stats.get(kind, []) if reporter else []:
            print(f"\n+++ {kind} earlier in this run: {report.nodeid}\n{report.longreprtext}",
                  file=out)
    out.flush()


def _tasks(loop) -> list:
    for _ in range(5):  # the set changes while another thread reads it: read again
        try:
            return list(asyncio.all_tasks(loop))
        except RuntimeError:
            continue
    return []
