"""Saved stream events on a real Postgres (Plan C.5, C.11, Part E #34): a reconnect gets
what it missed, a dead worker's request ends as `interrupted` exactly once, a worker called
dead can't add to it afterwards, and a follower wakes on a NOTIFY or the worker's death, not
a poll (R24, E097)."""

import asyncio
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.data.liveness import Liveness
from app.data.state_store import StateStore
from app.data.stream_store import Holder, RequestEnded, StreamStore, held_s
from app.orchestration.stream import follow

from .workers import conninfo

KEY = "session:abc"
INTERRUPTED = {"trace_id": "t1", "code": "interrupted", "message": "Interrupted."}
UNAVAILABLE = {"trace_id": "t1", "code": "unavailable", "message": "Unavailable."}


@pytest_asyncio.fixture
async def streams(async_engine):
    return StreamStore(async_engine)


@pytest_asyncio.fixture
async def live(async_engine):
    """This process's Liveness, on the test database."""
    liveness = Liveness(conninfo(async_engine), 5)
    yield liveness
    await liveness.close()


@pytest_asyncio.fixture
async def request_id(async_engine, other):
    rid = uuid.uuid4()
    assert await StateStore(async_engine).claim_request(KEY, rid, None, "t1", other.key)
    return rid


async def _sql(engine, sql: str, **params):
    async with engine.begin() as conn:
        result = await conn.execute(text(sql), params)
        return result.all() if result.returns_rows else []


def _ev(seq: int, name: str = "step") -> tuple[int, str, dict]:
    return seq, name, {"seq": seq, "trace_id": "t1", "name": "routed"}


async def _past_deadline(engine, seconds_left: float = -1) -> None:
    # clock: test_data_time
    await _sql(engine, "UPDATE chat_requests SET created_at = clock_timestamp() "
               "- make_interval(secs => :s)", s=held_s() - seconds_left)


async def test_saved_events_come_back_after_a_seq(streams, request_id, other):
    await streams.append("t1", [_ev(0, "accepted"), _ev(1), _ev(2)])
    assert [e[0] for e in await streams.after("t1", 0)] == [1, 2]
    assert (await streams.after("t1", -1))[0][2] == {"seq": 0, "trace_id": "t1",
                                                      "name": "routed"}
    state = await streams.find(KEY, request_id)
    assert (state.trace_id, state.finished) == ("t1", False)
    holder = await streams.holder("t1")
    assert (holder.finished, holder.worker_key, holder.alive) == (False, other.key, True)
    assert 0 < holder.seconds_left <= held_s()


async def test_someone_elses_request_is_not_found(streams, request_id):
    assert await streams.find("session:other", request_id) is None
    assert await streams.find(KEY, uuid.uuid4()) is None


async def test_the_terminal_event_ends_the_request_and_nothing_follows_it(
        streams, request_id):
    await streams.append("t1", [_ev(0), _ev(1, "done")], final=True)
    assert (await streams.find(KEY, request_id)).finished
    with pytest.raises(RequestEnded):
        await streams.append("t1", [_ev(2)])


async def test_a_dead_worker_ends_as_interrupted_once(streams, request_id, other):
    await streams.append("t1", [_ev(0), _ev(1)])
    assert await streams.interrupt("t1", INTERRUPTED, UNAVAILABLE) is None  # its lock is held
    await other.die()
    assert not (await streams.holder("t1")).alive  # at once: no time had to pass
    ended = await streams.interrupt("t1", INTERRUPTED, UNAVAILABLE)
    assert ended == (2, "error", {"seq": 2, **INTERRUPTED})
    assert await streams.interrupt("t1", INTERRUPTED, UNAVAILABLE) is None  # already ended
    # The worker comes back (a partition healed): it learns it must stop
    with pytest.raises(RequestEnded):
        await streams.append("t1", [_ev(2)])
    assert [e[1] for e in await streams.after("t1", -1)] == ["step", "step", "error"]


async def test_a_live_worker_past_the_deadline_ends_as_unavailable(streams, request_id,
                                                                    async_engine):
    """A worker frozen but alive keeps its lock: the request deadline ends it (E097 #2)."""
    await _past_deadline(async_engine)
    assert (await streams.holder("t1")).alive
    ended = await streams.interrupt("t1", INTERRUPTED, UNAVAILABLE)
    assert ended == (0, "error", {"seq": 0, **UNAVAILABLE})


async def test_a_worker_and_an_interrupt_racing_leave_one_end(streams, request_id, other,
                                                              async_engine):
    await other.die()
    for _ in range(10):
        await _sql(async_engine, "DELETE FROM stream_events")
        await _sql(async_engine, "UPDATE chat_requests SET finished_at = NULL")
        results = await asyncio.gather(
            streams.append("t1", [_ev(0), _ev(1, "done")], final=True),
            streams.interrupt("t1", INTERRUPTED, UNAVAILABLE), return_exceptions=True)
        ends = await _sql(async_engine, "SELECT count(*) FROM stream_events "
                          "WHERE event IN ('done', 'error')")
        assert ends == [(1,)], results


async def test_follow_replays_then_wakes_on_each_saved_event(streams, request_id, live):
    await streams.append("t1", [_ev(0), _ev(1)])
    seen: list[int] = []
    first = asyncio.Event()

    async def reader():
        async for event in follow(streams, "t1", 0, live):
            seen.append(event[0])
            first.set()

    task = asyncio.create_task(reader())
    await first.wait()
    assert seen == [1]
    await streams.append("t1", [_ev(2), _ev(3, "done")], final=True)  # its NOTIFY wakes it
    await task
    assert seen == [1, 2, 3]


async def test_follow_ends_at_once_when_the_worker_dies(streams, request_id, other, live):
    """No time passes in between: the follower's shared-lock wait is granted when the
    worker's connection closes (R24)."""
    await streams.append("t1", [_ev(0)])
    seen: list[tuple] = []
    first = asyncio.Event()

    async def reader():
        async for event in follow(streams, "t1", -1, live):
            seen.append((event[0], event[1], event[2].get("code")))
            first.set()

    task = asyncio.create_task(reader())
    await first.wait()
    await other.die()
    await task
    assert seen == [(0, "step", None), (1, "error", "interrupted")]


async def test_follow_ends_a_frozen_worker_at_the_deadline(streams, request_id,
                                                           async_engine, live):
    await streams.append("t1", [_ev(0)])
    await _past_deadline(async_engine, seconds_left=0.3)  # clock: request_deadline
    events = [e async for e in follow(streams, "t1", 0, live)]
    assert [(e[0], e[1], e[2]["code"]) for e in events] == [(1, "error", "unavailable")]


async def test_follow_ends_a_dead_request_as_interrupted(streams, request_id, other, live):
    await streams.append("t1", [_ev(0)])
    await other.die()
    events = [e async for e in follow(streams, "t1", 0, live)]
    assert [(e[0], e[1], e[2]["code"]) for e in events] == [(1, "error", "interrupted")]


class FakeLive:
    """A Liveness that never needs a database: these tests read a fake store."""

    async def key(self):
        return 1

    def held(self):
        return 1

    def changes(self, trace_id):
        import contextlib
        return contextlib.nullcontext(asyncio.Event())


async def test_follow_keeps_the_events_saved_as_the_request_ends():
    """The read finds nothing, then the request saves its last events and finishes
    before `follow` asks whether it has: those events still reach the person."""

    class Ending:
        reads = 0

        async def after(self, trace_id, seq):
            self.reads += 1
            return [] if self.reads == 1 else [_ev(2), _ev(3, "done")]

        async def holder(self, trace_id):
            return Holder(finished=True, worker_key=1, alive=True, seconds_left=10)

    assert [e[0] async for e in follow(Ending(), "t1", 1, FakeLive())] == [2, 3]


async def test_purge_keeps_recent_events_and_requests(streams, request_id, async_engine):
    await streams.append("t1", [_ev(0)])
    assert await streams.purge() == (0, 0)
    # clock: test_data_time
    await _sql(async_engine, "UPDATE stream_events SET created_at = now() - interval '11 min'")
    assert await streams.purge() == (1, 0)
    # clock: test_data_time
    await _sql(async_engine, "UPDATE chat_requests SET created_at = now() - interval '25 hours'")
    assert await streams.purge() == (0, 1)


async def test_deleting_a_user_deletes_their_requests_and_events(streams, async_engine):
    user = (await _sql(async_engine, "INSERT INTO users (email, username, password_hash) "
                       "VALUES ('d@x.io', 'd', 'h') RETURNING id"))[0][0]
    await StateStore(async_engine).claim_request(f"user:{user}", uuid.uuid4(), user, "t2")
    await streams.append("t2", [(0, "step", {"seq": 0})])
    await _sql(async_engine, "DELETE FROM users WHERE id = :u", u=user)
    assert await _sql(async_engine, "SELECT count(*) FROM stream_events") == [(0,)]


async def test_a_seq_already_saved_is_refused(streams, request_id):
    # Two writers on one request (a bug, or a worker resumed after a takeover): the
    # second gets RequestEnded rather than silently losing its event
    await streams.append("t1", [_ev(0)])
    with pytest.raises(RequestEnded):
        await streams.append("t1", [_ev(0)])


async def test_follow_stops_at_the_terminal_event_without_asking_again():
    class Store:
        calls: list[str] = []

        async def after(self, trace_id, seq):
            self.calls.append("after")
            return [(seq + 1, "step", {}), (seq + 2, "done", {})]

        async def holder(self, *a):
            self.calls.append("holder")

        async def interrupt(self, *a):
            self.calls.append("interrupt")

    store = Store()
    events = [e async for e in follow(store, "t1", 0, FakeLive())]  # type: ignore[arg-type]
    assert [e[1] for e in events] == ["step", "done"] and store.calls == ["after"]
