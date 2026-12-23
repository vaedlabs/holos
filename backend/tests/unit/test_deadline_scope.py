"""The scope over a whole chat job (R22) under uvloop, the loop uvicorn runs: its `time()` is
not `time.monotonic()`, and a deadline given as a point on the wrong clock cancelled every job
at once (found by the browser tests; the integration tests run on asyncio's own loop)."""

import asyncio
import time
from types import SimpleNamespace

import pytest
import uvloop

from app.orchestration import worker

pytestmark = pytest.mark.unit


def _job(deadline_in: float):
    return SimpleNamespace(deadline=time.monotonic() + deadline_in,
                           admitted=SimpleNamespace(trace_id="tr_x"))


def _run(coro_fn):
    return uvloop.run(coro_fn())


def test_a_job_that_finishes_inside_its_deadline_is_not_cancelled_under_uvloop(caplog):
    done, told = [], []

    async def quick():
        await asyncio.sleep(0.05)  # clock: test_slow_peer
        done.append(True)

    _run(lambda: worker._within_deadline(_job(deadline_in=5), quick, lambda: told.append(1)))
    assert done == [True] and not told and "a wait with no code" not in caplog.text


def test_a_job_stuck_past_its_deadline_and_grace_is_cancelled_under_uvloop(monkeypatch, caplog):
    async def stuck():
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "DEADLINE_GRACE_S", 0.1)
    job, told = _job(deadline_in=0.1), []
    started = time.monotonic()
    _run(lambda: worker._within_deadline(job, stuck, lambda: told.append(1)))
    assert told == [1]  # the person, at that moment
    assert "a wait with no code" in caplog.text
    assert 0.15 < time.monotonic() - started < 2  # at the deadline and grace, not before
