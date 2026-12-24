"""Postgres's connections killed mid-turn with pg_terminate_backend (R24 C): Postgres stays
up, the connections are gone at once. Each is an error the moment it's used, never a wait
(no clock of the test's: a wait would hang, and the run's guard names it). The person gets
a clear end, the lease is freed, and the next request is served."""

import asyncio

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.data.liveness import NS, get_liveness
from app.data.state_store import StateStore
from app.orchestration import worker

from .test_admission import guest, sql
from .test_chat import Models, _app, _events, _names, _payload, _physical, _post, _route

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def store(async_engine):
    return StateStore(async_engine)


OTHERS = "datname = current_database() AND pid <> pg_backend_pid()"  # each worker's own db
LOCK = (f"pid IN (SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND classid = {NS} "
        "AND granted)")
WHICH = {"every": OTHERS, "the lock's": f"{OTHERS} AND {LOCK}",
         "the work's": f"{OTHERS} AND NOT {LOCK}"}


async def _kill(async_engine, which: str) -> int:
    async with async_engine.connect() as conn:
        killed = await conn.execute(text(
            f"SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE {which}"))
        return int(killed.scalar_one())


@pytest.mark.parametrize("which", WHICH)
async def test_connections_killed_mid_coach_call(store, async_engine, engine, which):
    models = Models(router=[_route("physical")] * 2, physical=[_physical("glute_bridge")] * 2)
    coach = models.fakes["physical"]
    real_generate = coach.generate
    killed: list[asyncio.Task[int]] = []

    async def kill() -> int:
        count = await _kill(async_engine, WHICH[which])
        engine.dispose()  # the clean-up fixture's pooled connection was one of them
        return count

    async def generate(*args, **kwargs):
        if not killed:
            # Its own task: the lost lock cancels this job, maybe before the kill's reply
            killed.append(asyncio.ensure_future(kill()))
            await asyncio.shield(killed[0])
        return await real_generate(*args, **kwargs)

    coach.generate = generate  # type: ignore[method-assign]
    me = await guest(store)
    app = _app(store, async_engine, models)
    events = _events(await _post(app, me, _payload()))
    await worker.settle()
    key = get_liveness().held()
    assert await killed[0] >= 1
    if which == "the work's":  # the lock held: the pool reconnects, the turn goes on
        assert _names(events)[-1] == "done" and key is not None
    else:  # the lock gone: its jobs are ended at once, and it is let go
        assert events[-1] == ("error", events[-1][1]) and events[-1][1]["code"] == "unavailable"
        assert key is None
    assert await sql(async_engine, "SELECT count(*) FROM inflight_leases") == [(0,)]
    again = _events(await _post(app, me, _payload()))
    await worker.settle()
    assert _names(again)[-1] == "done"
    assert get_liveness().held() is not None  # a new lock, taken by the request
