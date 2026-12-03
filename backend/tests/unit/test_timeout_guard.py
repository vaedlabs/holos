"""The per-test limit stops a hung run from outside and says what waits (R22): also in the
teardown after a test failed, where pytest-timeout had cancelled its timer."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

BACKEND = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("which", ["test_that_fails", "test_that_passes"])
def test_a_teardown_that_never_ends_is_stopped_and_named(which):
    started = time.monotonic()
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "timeout=2",
         f"tests/unit/guard_hangs.py::{which}"],
        cwd=BACKEND, capture_output=True, text=True, timeout=60)
    out = run.stdout + run.stderr
    assert run.returncode == 1 and time.monotonic() - started < 30
    assert f"{which} still running after 2.0 s" in out
    assert "waiting at:" in out and "async_finalizer" in out
    if which == "test_that_fails":  # pytest's own summary is never reached
        assert "failed earlier in this run" in out and "fails, then its teardown waits" in out
