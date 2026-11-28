"""Start-up and shutdown (R10b): a restart stops the jobs, lets running chat requests end,
then waits for their traces, in that order (Plan C.5, Part E #34), and says so in the log; the
app has no `on_event` hooks left (Starlette 1.x dropped them; FastAPI's shim warns)."""

import logging
from types import SimpleNamespace

from app import main
from app.jobs import scheduler
from app.observability import background
from app.orchestration import worker


async def test_shutdown_stops_the_jobs_drains_the_chats_then_settles_the_traces(monkeypatch,
                                                                             caplog):
    done = []

    async def stop(task):
        done.append(("jobs", task))

    async def drain():
        done.append(("drain",))
        return 0

    async def settled():
        done.append(("settled",))

    monkeypatch.setattr(scheduler, "stop", stop)
    monkeypatch.setattr(worker, "drain", drain)
    monkeypatch.setattr(background, "settled", settled)
    caplog.set_level(logging.INFO, logger="app.main")
    await main.shutdown(SimpleNamespace(state=SimpleNamespace(jobs="the-jobs-task")))
    assert done == [("jobs", "the-jobs-task"), ("drain",), ("settled",)]
    assert [r.getMessage() for r in caplog.records] == [
        "shutdown: jobs stopped", "shutdown: chat requests drained",
        "shutdown: trace writes settled"]


async def test_requests_still_running_at_the_limit_are_logged(monkeypatch, caplog):
    async def drain():
        return 2

    async def settled():
        pass

    monkeypatch.setattr(worker, "drain", drain)
    monkeypatch.setattr(background, "settled", settled)
    await main.shutdown(SimpleNamespace(state=SimpleNamespace()))  # no jobs started
    assert "shutdown: 2 chat requests still running at the hard limit" in caplog.text


def test_the_app_uses_a_lifespan_not_on_event_hooks():
    assert main.app.router.lifespan_context is not None
    assert not main.app.router.on_startup and not main.app.router.on_shutdown
