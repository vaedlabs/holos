"""A worker process killed with SIGKILL mid-request (R24 C): no handler runs, so only the
kernel closing its connection tells Postgres, and that alone ends its request as
`interrupted` and frees its lease, at once. The other tests close the connection in this
process; these kill a real one."""

import asyncio
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.data.liveness import Liveness
from app.data.state_store import StateStore
from app.data.stream_store import StreamStore
from app.orchestration.stream import follow

from .test_admission import admit, guest, refused
from .workers import KilledProcess, conninfo

pytestmark = pytest.mark.process


@pytest_asyncio.fixture
async def victim(async_engine):
    process = await KilledProcess.start(async_engine)
    yield process
    await process.die()


@pytest_asyncio.fixture
async def live(async_engine):
    liveness = Liveness(conninfo(async_engine), 5)
    yield liveness
    await liveness.close()


async def test_a_killed_workers_request_ends_as_interrupted_at_once(async_engine, victim,
                                                                     live):
    streams = StreamStore(async_engine)
    assert await StateStore(async_engine).claim_request("session:k", uuid.uuid4(), None,
                                                        "t1", victim.key)
    await streams.append("t1", [(0, "step", {"seq": 0, "trace_id": "t1", "name": "routed"})])
    seen: list[tuple] = []
    first = asyncio.Event()

    async def reader():
        async for event in follow(streams, "t1", -1, live):
            seen.append((event[0], event[1], event[2].get("code")))
            first.set()

    task = asyncio.create_task(reader())
    await first.wait()  # the follower is waiting on the worker, mid-request
    await victim.die()
    await task
    assert seen == [(0, "step", None), (1, "error", "interrupted")]


async def test_a_killed_workers_lease_is_free_at_once(async_engine, victim):
    store = StateStore(async_engine)
    me = await guest(store)
    await admit(me, uuid.uuid4(), store)  # never released: its process is killed
    async with async_engine.begin() as conn:
        await conn.execute(text("UPDATE inflight_leases SET worker_key = :w"),
                           {"w": victim.key})
    assert (await refused(me, store)).code == "busy"
    await victim.die()
    held = await admit(me, uuid.uuid4(), store)
    await held.release()
