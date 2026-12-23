"""One user can't slow down another (P6.4, C.20, target §7).

User A sends 5 holistic plans with a web search, back to back; users B-J each send 5
one-coach requests. The app is real (admission, scheduler, gate, Postgres, streams); only
the models and the search are fakes. Each call takes what that kind of call took live,
between its measured p50 and p90 (`config/speeds.py`), the search 1-3 s (target §7):
the step's flat 1.5-4 s predates the measurements, and a router call at 4 s is past its
p99, which the breaker counts as a failure, so the fakes made the provider look broken.

A's load can reach B-J only through what they share in one process, so each is checked
for the event that would carry it, and then the time it would cost them:

* admission: none of B-J's requests is refused;
* the model slots (FairScheduler): none of B-J's calls waits for one;
* the database pool: never every connection out at once (the next would wait);
* the event loop: nothing holds it for more than 50 ms, a hold being the loop running
  code between two waits for events (`Loop`): a wait the system ends late, or the machine
  not running the process, is counted apart. asyncio's debug mode isn't used, as its own
  bookkeeping held the loop 54-208 ms where nothing else did (D096). The process starts
  as the app's does (`freeze_startup`): without it, the garbage collector's full scans
  held it 47-125 ms;
* their time: over the median of 3 runs, B-J's p95 stays within 25% of an idle server.

Each call's delay comes from its own words (the message and the call kind), never from
the order calls happen to run in, so the idle and loaded runs wait the same fake time.
"""

import asyncio
import gc
import hashlib
import os
import statistics
import sys
import threading
import time
import traceback
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event

from app.agents.schemas import MentalReply, NutritionReply, PhysicalReply, RouterReply
from app.agents.tools.web_search import WebSearch
from app.config import limits
from app.config.limits import PROVIDER_SLOTS
from app.config.speeds import MENTAL, NUTRITION, PHYSICAL, ROUTER, SUMMARY
from app.data.engine import ASYNC_POOL
from app.data.state_store import StateStore
from app.main import freeze_startup
from app.orchestration import fake_mode
from app.orchestration.fake_mode import RESULTS, _message, _result
from app.orchestration.services import build_services
from app.providers import FairScheduler, FakeProvider, ToolCall, ToolResult
from app.providers.fake import Slow

from .test_admission import account
from .test_chat import _app, _events, _payload, _post

pytestmark = [pytest.mark.load, pytest.mark.integration]

# B-J ask until about when A's plans end, so the load lasts the whole loaded run
ROUNDS = 3
PLANS, ASKS, OTHERS = 5, 10, 9
SPEEDS = {"RouterReply": ROUTER, "PhysicalReply": PHYSICAL, "NutritionReply": NUTRITION,
          "MentalReply": MENTAL, "summary": SUMMARY}
SEARCH_S = (1.0, 3.0)  # clock: test_scaled_limit
# The run's own bound, as a guard against a hang: every call at its slowest, 3 rounds of
# A's plans (router, nutrition's two calls and its search, summary) and B-J's idle run
PLAN_S = ROUTER.p90 + 2 * NUTRITION.p90 + SEARCH_S[1] + SUMMARY.p90  # clock: test_scaled_limit
ASK_S = ROUTER.p90 + PHYSICAL.p90  # clock: test_scaled_limit
# clock: test_hang_guard
pytestmark.append(pytest.mark.timeout(int(2 * ROUNDS * (PLANS * PLAN_S + ASKS * ASK_S))))

# The push limit leaves room for a shared runner's noise; the nightly run holds it to the
# strict one (P6.5)
WITHIN = 1.10 if os.environ.get("LOAD_STRICT") == "1" else 1.25
STALL_S = 0.05  # clock: test_scaled_limit
TICK_S = 0.005  # clock: test_scaled_limit


def delay(low: float, high: float, *words: str) -> float:
    """Between low and high, the same for the same words in every run."""
    digest = hashlib.sha256("|".join(words).encode()).digest()
    return low + (high - low) * int.from_bytes(digest[:4]) / 2**32


def respond(call) -> Slow:
    message = _message(call)
    kind = call.schema.__name__ if call.schema else "summary"
    searched = any(isinstance(m, ToolResult) for m in call.messages)
    if call.schema is RouterReply:
        agents = ["physical", "nutrition", "mental"] if message.startswith("plan") else ["physical"]
        result = _result(RouterReply(kind="coaching", agents=agents, reply=None))
    elif call.schema is NutritionReply and call.tools and not searched:
        result = _result(tool_calls=(ToolCall("s-1", "web_search", {"query": message}),))
    elif call.schema is NutritionReply:
        result = _result(NutritionReply(
            kind="plan", summary="Dal and rice make a good dinner.", items=[], notes=[],
            source_ids=["s1"], follow_up=None, risk_flag=False, photo_shows_food=None))
    elif call.schema is PhysicalReply:
        result = fake_mode._physical(call)
    elif call.schema is MentalReply:
        result = fake_mode._mental(call)
    else:
        result = _result(text="")  # the holistic summary: each coach's reply stands
    speed = SPEEDS[kind]
    return Slow(delay(speed.p50, speed.p90, message, kind, str(searched)), result)


class Search:
    async def search(self, query: str, **kwargs) -> dict:
        await asyncio.sleep(delay(*SEARCH_S, query, "search"))  # clock: test_slow_peer
        return {"results": RESULTS}


class Watched(FairScheduler):
    """The scheduler, noting each principal that had to wait for a slot: one it couldn't
    run at once. A call that joins a queue it can run past is granted in the same step."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.waited: set[str] = set()

    async def acquire(self, provider, principal, start_by=None):
        if not self._can_run(provider, principal):
            self.waited.add(principal)
        await super().acquire(provider, principal, start_by)


@contextmanager
def pool_watch(engine):
    """The most connections out at once."""
    pool, most = engine.sync_engine.pool, [0]

    def out(*_):
        most[0] = max(most[0], pool.checkedout())

    event.listen(pool, "checkout", out)
    try:
        yield most
    finally:
        event.remove(pool, "checkout", out)


@pytest_asyncio.fixture
async def store(async_engine):
    return StateStore(async_engine)


class Loop:
    """What the loop watch saw. The loop is held while it runs code between two waits for
    events (the selector), so a hold is one such stretch; a wait the system ends late holds
    nothing the app could have run. A stretch counts unless the process wasn't running:
    the CPU idle and the watcher thread late too (a blocking call lets the watcher run, the
    garbage collector and other work use the CPU). That pause is the machine's (D096)."""

    def __init__(self):
        self.late: list[float] = []  # each tick: how late the loop woke it, for the report
        self.busy: list[tuple[float, float, float]] = []  # from, to, the process's CPU
        self.unrun: list[tuple[float, float]] = []  # when the watcher itself was late
        self.held: dict[str, float] = {}
        self.out = [time.monotonic(), time.process_time()]  # last left the selector

    def _paused(self, start: float, end: float, cpu: float) -> bool:
        return cpu < (end - start) / 2 and any(a < end and b > start for a, b in self.unrun)

    def holds(self) -> list[float]:
        return [end - start for start, end, cpu in self.busy if not self._paused(start, end, cpu)]

    def pauses(self) -> list[float]:
        return [end - start for start, end, cpu in self.busy if self._paused(start, end, cpu)]


@asynccontextmanager
async def loop_watch():
    """How long the loop ran between waits, and where it was held (the main thread's stack,
    read by a thread of its own while the loop runs too long)."""
    main, done, seen = threading.main_thread().ident, asyncio.Event(), Loop()
    selector = asyncio.get_running_loop()._selector
    wait, waiting = selector.select, [False]

    def select(timeout=None):  # clock: test_ticker
        start, cpu = time.monotonic(), time.process_time()
        if start - seen.out[0] > STALL_S:  # clock: test_scaled_limit
            seen.busy.append((seen.out[0], start, cpu - seen.out[1]))
        waiting[0] = True
        try:
            return wait(timeout)
        finally:
            waiting[0] = False
            seen.out[:] = [time.monotonic(), time.process_time()]

    async def ticks():
        while not done.is_set():
            asked = time.monotonic()
            await asyncio.sleep(TICK_S)  # clock: test_ticker
            seen.late.append(time.monotonic() - asked - TICK_S)

    def watch():
        while not done.is_set():
            asked = time.monotonic()
            time.sleep(TICK_S)  # clock: test_ticker
            now = time.monotonic()
            if now - asked - TICK_S > STALL_S:  # clock: test_scaled_limit
                seen.unrun.append((asked, now))
            ran = now - seen.out[0]
            if not waiting[0] and ran > STALL_S:  # clock: test_scaled_limit
                stack = traceback.format_stack(sys._current_frames()[main])
                where = "".join(stack[-6:])
                seen.held[where] = max(seen.held.get(where, 0.0), ran)

    selector.select = select
    ticker, watcher = asyncio.create_task(ticks()), threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield seen
    finally:
        done.set()
        await ticker
        watcher.join()
        del selector.select  # the class's own again


def p95(values: list[float]) -> float:
    return statistics.quantiles(values, n=20)[18]


async def _run(store, async_engine, name: str, loaded: bool):
    """B-J's times, the B-J and the others that waited for a model slot."""
    scheduler = Watched(provider_slots={**PROVIDER_SLOTS, "fake": PROVIDER_SLOTS["openai"]})
    services = build_services(FakeProvider(name="fake", respond=respond),
                              search=WebSearch(Search(), store), scheduler=scheduler)
    app = _app(store, async_engine, SimpleNamespace(services=services))
    a = await account(store, async_engine, email=f"{name}-a@example.com", ipk=f"{name}-a")
    others = [await account(store, async_engine, email=f"{name}-{i}@example.com",
                            ipk=f"{name}-{i}") for i in range(OTHERS)]
    times: list[float] = []

    async def send(who, message) -> float:
        began = time.monotonic()
        response = await _post(app, who, _payload(message))
        took = time.monotonic() - began
        events = _events(response)
        assert response.status_code == 200 and events[-1][0] == "done", (message, events[-1:])
        return took

    async def heavy():
        for k in range(PLANS):
            await send(a, f"plan my week {k}: a leg workout, dinners and sleep")

    async def light(i, who):
        for k in range(ASKS):
            times.append(await send(who, f"a leg workout {i}-{k}"))

    await asyncio.gather(*([heavy()] if loaded else []),
                         *(light(i, who) for i, who in enumerate(others)))
    keys = {who.principal_key for who in others}
    return times, scheduler.waited & keys, scheduler.waited - keys


async def test_one_user_cannot_slow_the_others(store, async_engine, monkeypatch):
    # Caps refuse at once, never slow anyone (their own tests), and the per-user ones are
    # counted per user, so no other's load reaches them: out of the way here, where 6 runs
    # pass the day's global spend and B-J ask 10 times a minute
    for cap in ("ACCOUNT_DAY_USD", "GLOBAL_DAY_USD", "GLOBAL_MONTH_USD"):
        monkeypatch.setattr(limits, cap, limits.GLOBAL_MONTH_USD * 1000)
    monkeypatch.setattr(limits, "REQUESTS_PER_MINUTE", ASKS + PLANS)
    frozen = freeze_startup()
    try:
        await _measure(store, async_engine, frozen)
    finally:
        gc.unfreeze()  # the next test starts as it would have


async def _measure(store, async_engine, frozen: int) -> None:
    ratios, rows = [], []
    with pool_watch(async_engine) as most:
        async with loop_watch() as seen:
            for r in range(ROUNDS):
                idle, waited, _ = await _run(store, async_engine, f"idle{r}", loaded=False)
                assert not waited, f"waited for a model slot on an idle server: {waited}"
                busy, waited, a_waited = await _run(store, async_engine, f"busy{r}", loaded=True)
                assert not waited, f"B-J waited for a model slot behind A: {waited}"
                ratios.append(p95(busy) / p95(idle))
                rows.append(f"run {r + 1}: idle p95 {p95(idle):.2f} s, loaded {p95(busy):.2f} s, "
                            f"x{ratios[-1]:.3f}; A waited on itself: {bool(a_waited)}")
    pool = ASYNC_POOL["pool_size"] + ASYNC_POOL["max_overflow"]
    holds, pauses = seen.holds(), seen.pauses()
    report = "\n".join([*rows, f"median x{statistics.median(ratios):.3f}; connections out at "
                        f"most {most[0]} of {pool}; the loop late at most "
                        f"{max(seen.late) * 1000:.1f} ms, held over {STALL_S * 1000:.0f} ms "
                        f"{len(holds)} times; the machine paused the process {len(pauses)} "
                        f"times, at most {max(pauses, default=0) * 1000:.0f} ms; "
                        f"{frozen} objects frozen at the start"])
    print(report)
    assert not holds, f"{report}\nheld at:\n" + "\n".join(
        f"{gap * 1000:.0f} ms:\n{where}" for where, gap in seen.held.items())
    assert most[0] < pool, report
    assert statistics.median(ratios) <= WITHIN, report
