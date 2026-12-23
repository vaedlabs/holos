"""Chat requests run as tasks of their own, not of the connection (Plan C.5, Part E #34).

    spawn(run_job(job, services, streams, version, live), live, streams, trace_id)
    await drain()                            # a planned restart: let running ones end
    problems = await settle()                # tests: every task's end, and how each ended

However a job's task ends (its final event, a bug, a cancel, anything), its streams end
then, the live one first: `run_job` sends `error` `unavailable` before it cleans up, and a
done-callback does if the job never got that far (R22). Each call the job makes ends by its
own deadline, the database's limits, or the watcher when the database is lost (watch.py).

A request lives while its process holds its worker lock (data/liveness.py): no heartbeat.
If the process loses its lock while it runs, every job under that key is cancelled at
once, so its streams end with `unavailable` and it writes nothing more (R24, E097).
"""

import asyncio
import logging
import time
import weakref
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from app.config import speeds
from app.data.liveness import WORKER_KEY, Liveness, get_liveness
from app.data.stream_store import Event, RequestEnded, StreamStore
from app.observability.background import record
from app.observability.request_id import TRACE_ID
from app.orchestration.coordinator import ChatJob, run_chat
from app.orchestration.services import Services
from app.orchestration.stream import LiveSink

log = logging.getLogger(__name__)

# A job still running past the request deadline and its grace is stuck, on the database or
# on something with no code: it is cancelled at its await and the person's stream ends with
# `unavailable`. Cancelling a wait on a silent database takes psycopg up to 10 s more (D093)
DEADLINE_GRACE_S = speeds.DEADLINE_GRACE_S

_running: set[asyncio.Task[None]] = set()
# Since the last settle(): which tasks ended badly, and how. Bounded: in a running server only
# the shutdown reads it, and a long-lived process must not grow with every failed job
_ended_badly: deque[str] = deque(maxlen=100)
_draining = False
# Running chat jobs and the worker key each runs under, to end them if the key's lock is lost
_jobs: dict[asyncio.Task[Any], int] = {}
_watched: "weakref.WeakSet[Liveness]" = weakref.WeakSet()


def _lock_lost(key: int) -> None:
    for task, job_key in list(_jobs.items()):
        if job_key == key:
            log.error("chat job cancelled: its worker lock was lost (key=%d)", key)
            task.cancel()


def _watch_lock(live: Liveness) -> None:
    if live not in _watched:
        live.on_lost(_lock_lost)
        _watched.add(live)


def draining() -> bool:
    return _draining


def running() -> int:
    return len(_running)


def spawn(coro: Coroutine[Any, Any, None], live: LiveSink | None = None,
          streams: StreamStore | None = None, trace_id: str = "") -> asyncio.Task[None]:
    """Run `coro` as a task of its own. With `live`, the task's end ends the stream: a
    callback runs however the task ends, even cancelled before it started."""
    task = asyncio.get_running_loop().create_task(coro)
    _running.add(task)
    task.add_done_callback(_running.discard)
    task.add_done_callback(_note_end)
    if live is not None:
        task.add_done_callback(lambda done: _ended(done, live, streams, trace_id))
    return task


def _note_end(task: asyncio.Task[Any]) -> None:
    if task.cancelled() or task.exception() is not None:
        _ended_badly.append(f"{task.get_name()}: {cause(task)}")


def _ended(task: asyncio.Task[Any], live: LiveSink, streams: StreamStore | None,
           trace_id: str) -> None:
    if live.ended:
        return
    log.error("chat job ended without its final event: trace=%s cause=%s", trace_id,
              cause(task))
    tail = live.end(trace_id)
    if streams is not None:
        spawn(_end_saved(streams, trace_id, tail))


async def _end_saved(streams: StreamStore, trace_id: str, tail: list[Event]) -> None:
    try:
        await streams.end(trace_id, tail)
    except Exception:
        log.exception("saved stream not ended: trace=%s; a reconnect ends it once the "
                      "worker's lock or the request deadline goes", trace_id)


def waiting_at(task: asyncio.Task[Any] | None) -> str:
    """Where a task waits: each coroutine down its await chain, outermost first (a task's
    own stack shows only the outermost one)."""
    steps = []
    awaiting = task.get_coro() if task is not None else None
    while awaiting is not None:
        frame = getattr(awaiting, "cr_frame", None) or getattr(awaiting, "ag_frame", None) \
            or getattr(awaiting, "gi_frame", None)
        if frame is not None:
            code = frame.f_code
            steps.append(f"{code.co_name} ({code.co_filename.rsplit('/', 1)[-1]}:{frame.f_lineno})")
        awaiting = (getattr(awaiting, "cr_await", None) or getattr(awaiting, "ag_await", None)
                    or getattr(awaiting, "gi_yieldfrom", None))
    return " > ".join(steps) or "unknown"


def cause(task: asyncio.Task[Any]) -> str:
    """How a finished task ended, in words."""
    if task.cancelled():
        return "cancelled"
    exc = task.exception()
    return "returned" if exc is None else f"{type(exc).__name__}: {exc}"


async def settle() -> list[str]:
    """Wait until every spawned task has ended, by its own end, not a clock; the ones that
    ended by a cancel or an exception since the last call, with how (tests and the evals
    read them)."""
    while pending := set(_running):
        await asyncio.wait(pending)
    problems = list(_ended_badly)
    _ended_badly.clear()
    return problems


async def drain() -> None:
    """Take no new requests and wait for the running ones to end."""
    global _draining
    _draining = True
    await settle()


def _reset_for_tests() -> None:
    global _draining
    _draining = False
    _ended_badly.clear()
    _jobs.clear()


async def run_job(job: ChatJob, services: Services, streams: StreamStore,
                  contract_version: int, live: LiveSink) -> None:
    trace_id = job.admitted.trace_id
    # The job outlives its request: its lines carry the trace (and the request ID the task
    # was started with), whichever request is reading the stream (R14)
    TRACE_ID.set(trace_id)
    helpers: list[asyncio.Task[Any]] = []
    tail: list[Event] = []  # what the live stream was ended with, if the job broke

    key = job.admitted.worker_key
    task = asyncio.current_task()
    if key is not None and task is not None:
        _watch_lock(get_liveness())
        _jobs[task] = key
        WORKER_KEY.set(key)  # save_turn writes only while this key's lock is held

    async def work() -> None:
        helpers.append(asyncio.create_task(job.composer.still_working()))
        await job.composer.accepted(contract_version)
        await run_chat(job, services)

    try:
        await _within_deadline(job, work, lambda: tail.extend(live.end(trace_id)))
    except RequestEnded:
        log.warning("chat request ended elsewhere (interrupted): trace=%s", trace_id)
    except Exception:
        log.exception("chat worker failed: trace=%s cause=bug", trace_id)
    finally:
        # The person first: everything below may wait on the database, and the composer's
        # own lock may be held by a helper that does (R22)
        tail += live.end(trace_id)
        # A helper that failed is logged; it never keeps the lease or the trace back
        # (a "still working" that lost its race to the end did, found in CI)
        for task in helpers:
            task.cancel()
        for task in helpers:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("chat helper failed: trace=%s cause=bug", trace_id)
        if tail:
            log.error("chat job ended without its final event: trace=%s", trace_id)
            await _end_saved(streams, trace_id, tail)
        try:
            await job.admitted.release()
        except Exception:  # free anyway once the request has ended; the trace is still kept
            log.exception("lease not released: trace=%s", trace_id)
        if task is not None:
            _jobs.pop(task, None)
        record(job.store.engine, job.outcome)  # after the response; never delays it


async def _within_deadline(job: ChatJob, work: Callable[[], Awaitable[None]],
                           tell: Callable[[], None]) -> None:
    """The person was promised an answer or an error within the request's deadline. Each
    call carries it, but a wait nobody listed has no code to end it: past the deadline and
    its grace the job is cancelled at its await, an absolute deadline over the whole job (a
    cancel scope, as in Trio, gRPC and Go), and `run_job` ends the stream (R22). The
    traceback of the cancellation names where it waited."""
    # A length of time, not `timeout_at`: the job's deadline is on time.monotonic()'s clock, and
    # the loop's own (uvloop's, under uvicorn) is another, so an absolute one would be wrong
    left = max(job.deadline + DEADLINE_GRACE_S - time.monotonic(), 0)
    scope = asyncio.timeout(left)
    # The person at that moment: the cancellation itself can take psycopg 10 s (D093)
    told = asyncio.get_running_loop().call_later(left, tell)
    try:
        async with scope:
            await work()
    except TimeoutError:
        if not scope.expired():
            raise  # a TimeoutError of the job's own, not the scope's
        log.error("chat job cancelled at its deadline and grace, a wait with no code: "
                  "trace=%s cause=bug", job.admitted.trace_id, exc_info=True)
    finally:
        told.cancel()
