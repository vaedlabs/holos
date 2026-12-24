"""ResilientProvider: deadlines, backup calls, retries, the fallback route and a circuit
breaker per provider (Plan C.9). Every time rule reads the call's measured Speed.

* A streaming call (Part E #35, R24 E097 #6) has two stages (D100). Before the response
  headers it is silent, so a clock ends it: STALL_FIRST_S, or its deadline if sooner
  (ProviderStalled no_headers, or ProviderTimeout). After them events keep coming, so
  no clock but the gap rule: no event for STALL_GAP_S → ProviderStalled. A reply that
  keeps writing ends when complete, at max_output_tokens or when the connection closes,
  never at its deadline.
* A non-streaming call shows nothing until it ends: bounded at its deadline.
* A slow call gets one identical backup call (Backups): a streaming call still waiting
  for its headers at its kind's live p90 (never once answered); a non-streaming call
  still running at its kind's live p90. Only if the p50 is still left, a slot is free at
  once, backups are under 10% of the process's last 200 calls (not capped for the
  router's, R20) and the budget allows it. The first reply wins; the cancelled call is
  charged at the winner's usage.
* Retry on 429, 5xx and timeouts: once, at once, unless the provider asked for a wait
  (Retry-After), and only if the call's p95 + 0.5 s is left after it. A longer
  Retry-After gives the route up at once. A retry or the fallback sends the person a
  `still_working` step (E097 #4).
* Then the fallback (another model or provider), with the same rules.
* Breaker per provider, on counts (E097 #8): a call is bad if it fails retryably (a
  stall included) or, not streaming, is still running at its p99; a timeout at our own
  deadline is neither good nor bad (for a non-streaming call, only before its p99).
  Opens after 5 bad calls in a row; then the next call is its one trial (half-open):
  good closes it, bad reopens it, and while it runs other calls fail fast.
* An account failure (key rejected, out of credit) opens the breaker at once and logs
  one alert line; it isn't retried, but a fallback route may run.
* Bad requests and malformed replies are not retried here: they say nothing about
  provider health. The agent's own retry (C.10 step 6) handles malformed replies.
* Every attempt, also one that never went out, is recorded on the plan's trace with
  its timings, the provider's request ID and its cause (Part E #39).
"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from pydantic import BaseModel

from app.config.speeds import TIMEOUT_OVERSHOOT_S, Speed
from app.observability.tracer import Attempt, Role, Trace

from .base import (
    AccountFailure,
    BadRequest,
    GenerateOptions,
    LLMProvider,
    LLMResult,
    MalformedOutput,
    Message,
    OverBudget,
    ProviderError,
    ProviderStalled,
    ProviderTimeout,
    RateLimited,
    ToolSpec,
    Turn,
    Usage,
)
from .base import ProviderUnavailable as Unavailable
from .scheduler import FairScheduler

log = logging.getLogger(__name__)

# One retry, at once: a wait of our own guesses when the provider recovers; a
# Retry-After is its own answer, honoured in full (R24)
MAX_RETRIES = 1
BREAKER_BAD_CALLS = 5  # bad calls in a row that open the breaker
SPEED_WINDOW = 200  # the live p90 is taken over this many recent calls of a kind
SPEED_MIN_SAMPLES = 50  # below this, the measured table's p90 is used
BACKUP_CALLS = 200  # backups are counted over this many recent calls
BACKUP_SHARE = 0.1  # at most this share of them are backups
# Kinds of call whose backups the share doesn't cap (owner, 1 Dec 2026, R20 3-a): the
# router's is about $0.0001 and every turn waits on it; in a slow spell the cap ran out
# just when backups were needed. The budget still has to allow each one
UNCAPPED = frozenset({"router"})
# Silence rules for streaming calls (Part E #35, D100). The wait is before the response
# headers: p90 2.2 s, at most 2.8 s on a quiet hour (23 Dec 2026); in a slow hour (29 Oct
# 2026) healthy calls took up to 13.9 s to first output, so 20 s for the headers. After
# them no gap between events was over 0.75 s (D100; 0.6 s on 29 Oct)
STALL_FIRST_S = 20.0  # clock: model_headers_wait
STALL_GAP_S = 5.0  # clock: model_gap
# The account check (R24 step 5.8, owner's 3a): the least a call can ask for (the
# Responses API's minimum). A refused key or no credit comes back as an error at once,
# billed nothing; an accepted one costs these few tokens
CHECK_TOKENS = 16
CHECK_KIND = "account_check"  # its own times, apart from the coach's; never backed up
CHECK_CALL = {"messages": [Turn("user", "ok")], "system": None, "tools": None, "schema": None}


@dataclass
class CircuitBreaker:
    """Counts, not time (R24, E097 #8): BREAKER_BAD_CALLS bad calls in a row open it, and
    the next call is its one trial. A wait would only guess when the provider is back;
    the trial asks it, one call at a time."""

    state: str = "closed"  # closed, open, half_open (a trial is running)
    account: bool = False  # opened because the provider refused our account
    bad_in_a_row: int = 0
    # The account not yet asked since the process started (the live service sets it):
    # the next request checks it first, so a bad key or no credit shows before any work
    unchecked: bool = False

    def checks_account(self) -> bool:
        """This request asks the account first: the first since startup, or the trial of
        a breaker the account opened. Only one at a time: a trial is one call."""
        if self.unchecked:
            self.unchecked = False
            return True
        return self.account and self.state == "half_open"

    def allow(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "open":
            self.state = "half_open"  # this call is the trial
            return True
        return False  # a trial is running

    def refusing(self) -> bool:
        """A trial is running: admission refuses rather than start a doomed request."""
        return self.state == "half_open"

    def trip_account(self, provider: str) -> None:
        """The provider refused our account: open now, whatever the recent calls."""
        if not (self.account and self.state != "closed"):
            log.error("ALERT provider_account: %s refused our account (key or credit); "
                      "each request tries it once until it answers", provider)
        self.state, self.account, self.bad_in_a_row = "open", True, 0

    def end_trial(self) -> None:
        """The trial call was never made, or said nothing (our own deadline): another
        may try."""
        if self.state == "half_open":
            self.state = "open"

    def record_success(self) -> None:
        self._record(bad=False)

    def record_failure(self) -> None:
        self._record(bad=True)

    def _record(self, bad: bool) -> None:
        if self.state == "half_open":
            self.state = "open" if bad else "closed"
            self.account = self.account and bad
            self.bad_in_a_row = 0
            return
        if self.state == "open":
            return  # a call that started before the breaker opened
        self.bad_in_a_row = self.bad_in_a_row + 1 if bad else 0
        if self.bad_in_a_row >= BREAKER_BAD_CALLS:
            self.state, self.bad_in_a_row = "open", 0


class Breakers:
    """One breaker per provider name, shared by every request in the process."""

    def __init__(self) -> None:
        self._breakers: dict[str, CircuitBreaker] = {}

    def __getitem__(self, provider: str) -> CircuitBreaker:
        if provider not in self._breakers:
            self._breakers[provider] = CircuitBreaker()
        return self._breakers[provider]


class Backups:
    """When a slow call gets a backup (Part E #32), shared by every request in the
    process. Provider speed drifts from day to day (Part D: the median doubled
    overnight), so the threshold is the live p90 of each kind of call, and backups
    are capped at 10% of the last 200 calls, backups included (at least 1): a count, not
    a time window (R24, E097 #5)."""

    def __init__(self) -> None:
        self._times: dict[str, deque[float]] = {}
        self._recent: deque[bool] = deque(maxlen=BACKUP_CALLS)  # True: a backup

    def threshold(self, kind: str, table: Speed, streaming: bool = False) -> float:
        times = self._times.get(kind)
        if not times or len(times) < SPEED_MIN_SAMPLES:
            return (table.first_p90 or table.p90) if streaming else table.p90
        ordered = sorted(times)
        return ordered[int(0.9 * len(ordered))]

    def record_time(self, kind: str, seconds: float) -> None:
        """A call's time to its headers (streaming) or to its reply; a cancelled
        call's time so far. Cancelled calls all ran past the threshold, so they still
        count on the right side of p90."""
        self._times.setdefault(kind, deque(maxlen=SPEED_WINDOW)).append(seconds)

    def note_call(self) -> None:
        self._recent.append(False)

    def take(self, kind: str | None = None) -> bool:
        """Room for one more backup in the recent calls' share (any for an UNCAPPED
        kind); takes it if so."""
        if kind not in UNCAPPED and sum(self._recent) + 1 > max(
                1, BACKUP_SHARE * len(self._recent)):
            return False
        self._recent.append(True)
        return True


class Meter(Protocol):
    """The budget for one caller's calls (C.13); budget.CallMeter in the app."""

    async def reserve(self, options: GenerateOptions) -> Any | None:
        """A hold for the call's maximum cost, or None if a cap has no room."""

    async def settle(self, hold: Any, options: GenerateOptions, usage: Usage) -> None:
        """The call reported its usage."""

    async def keep(self, hold: Any) -> None:
        """Usage unknown (timed out, cancelled, unparsable): spent at the maximum."""

    async def release(self, hold: Any) -> None:
        """Not billed (429, 5xx, refused) or never sent."""


@dataclass(frozen=True)
class CallPlan:
    deadline: float  # clock time the result is needed by (C.10 step 9)
    speed: Speed  # the measured speed of this kind of call (config/speeds.py)
    principal: str  # scheduler fairness key
    meter: Meter | None = None
    kind: str = ""  # names the call's kind for its live speed (Backups); "" = table only
    trace: Trace | None = None  # the request's trace; None: a trace of this call alone


@dataclass
class _Race:
    usage: Usage | None = None  # the winning call's usage, to charge the cancelled one


@dataclass
class _Watch:
    """One streaming call's progress, for the silence rules and the backup decision."""

    started: float
    opened: float | None = None  # the response headers came
    first_output: float | None = None
    last_event: float | None = None  # the headers or any event since
    # Set with `opened`: the watcher moves from the header wait to the gap rule at once
    answered: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True)
class Route:
    provider: LLMProvider
    options: GenerateOptions


# Errors after which the call wasn't billed; any other end keeps the full reservation
_NOT_BILLED = (RateLimited, Unavailable, BadRequest)
# Holds still settling after their call was cancelled: the shield keeps them running, and
# settled() lets a planned restart (worker.drain) and the tests wait for their end
_settling: set[asyncio.Task[None]] = set()


async def settled() -> None:
    """Every hold a cancelled call was settling has been written (each ends by its own end,
    the database's limits ending a stuck one)."""
    loop = asyncio.get_running_loop()
    if mine := {t for t in _settling if t.get_loop() is loop}:  # another loop's can't be awaited
        await asyncio.wait(mine)


class ResilientProvider:
    def __init__(
        self,
        primary: Route,
        fallback: Route | None,
        breakers: Breakers,
        scheduler: FairScheduler | None = None,
        backups: Backups | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        stall_first_s: float = STALL_FIRST_S,
        stall_gap_s: float = STALL_GAP_S,
    ):
        self._routes = [r for r in (primary, fallback) if r is not None]
        self._stall_first_s = stall_first_s
        self._stall_gap_s = stall_gap_s
        self._breakers = breakers
        self._scheduler = scheduler or FairScheduler(clock=clock)
        self._backups = backups or Backups()
        self._sleep = sleep
        self._clock = clock

    async def generate(
        self,
        messages: list[Message],
        *,
        plan: CallPlan,
        system: str | None = None,
        tools: list[ToolSpec] | None = None,
        schema: type[BaseModel] | None = None,
    ) -> LLMResult:
        call = {"messages": messages, "system": system, "tools": tools, "schema": schema}
        if plan.trace is None:
            plan = replace(plan, trace=Trace("untraced", self._clock))
        last: ProviderError | None = None
        for n, route in enumerate(self._routes):
            if n:
                _trace(plan).step("still_working", outcome="fallback", detail=plan.kind)
            try:
                return await self._route(route, plan, call, fallback=n > 0)
            except ProviderError as exc:
                if not (exc.retryable or isinstance(exc, AccountFailure)):
                    raise
                last = exc
        assert last is not None
        raise last

    async def check_account(self, plan: CallPlan) -> None:
        """The account check with no request after it: a start that must fail on a bad key
        or no credit before anyone uses it (the verify-holos skill). AccountFailure if
        refused; a provider that is down or silent raises that error, as any call does."""
        route = self._routes[0]
        breaker = self._breakers[route.provider.name]
        breaker.unchecked = False  # asked now: no request needs to ask again
        if plan.trace is None:
            plan = replace(plan, trace=Trace("untraced", self._clock))
        await self._check_account(route, plan, breaker)

    def _left(self, plan: CallPlan) -> float:
        return plan.deadline - self._clock()

    async def _route(self, route: Route, plan: CallPlan, call: dict[str, Any],
                     fallback: bool) -> LLMResult:
        breaker = self._breakers[route.provider.name]
        for attempt in range(MAX_RETRIES + 1):
            role: Role = "retry" if attempt else "fallback" if fallback else "first"
            if not breaker.allow():
                # Left open by an account failure: the person is told the service is down
                kind = AccountFailure if breaker.account else Unavailable
                exc = kind("circuit open", route.provider.name, cause="circuit_open")
                _trace(plan).end(self._record(plan, route, role), exc)
                raise exc
            try:
                if breaker.checks_account():
                    await self._check_account(route, plan, breaker)
                return await self._attempt(route, plan, call, breaker, role)
            except ProviderError as exc:
                if not exc.retryable or attempt == MAX_RETRIES or breaker.state != "closed":
                    raise
                wait = exc.retry_after or 0.0
                # clock: stage_deadlines
                if self._left(plan) - wait < plan.speed.p95 + TIMEOUT_OVERSHOOT_S:
                    raise  # no time for a retry to succeed: give the route up now
                _trace(plan).step("still_working", outcome="retry", detail=plan.kind)
                if wait:
                    await self._sleep(wait)  # clock: model_retry_after
        raise AssertionError("unreachable")

    async def _check_account(self, route: Route, plan: CallPlan,
                             breaker: CircuitBreaker) -> None:
        """One minimal call before the request's own (owner's 3a). Refused (key or credit):
        AccountFailure now, and the breaker stays open. Any answer means the account was
        taken: the breaker closes and the request goes on. Silent or down: that error, as
        for any call; the header wait ends a check that hangs."""
        check = Route(route.provider, replace(route.options, max_output_tokens=CHECK_TOKENS))
        try:
            await self._attempt(check, replace(plan, kind=CHECK_KIND), CHECK_CALL, breaker,
                                "check")
        except (BadRequest, MalformedOutput):
            pass  # it answered, cut short by the token cap or not: the account is good

    async def _attempt(self, route: Route, plan: CallPlan, call: dict[str, Any],
                       breaker: CircuitBreaker, role: Role) -> LLMResult:
        """One try, with its backup call if it runs slow; records it on the breaker."""
        name = route.provider.name
        record = self._record(plan, route, role)
        try:
            hold = await self._reserve(plan, route.options)
            try:
                await self._scheduler.acquire(name, plan.principal,
                                              start_by=plan.deadline - plan.speed.p95)
            except BaseException:
                await asyncio.shield(self._release(plan, hold))
                raise
        except BaseException as exc:
            breaker.end_trial()  # no call was made
            _trace(plan).end(record, exc)
            raise
        record.queued_ms = _trace(plan).ms() - record.began_ms
        started = self._clock()
        streaming = _streams(route)
        try:
            result = await self._race(route, plan, call, hold, breaker, record)
        except ProviderError as exc:
            if isinstance(exc, ProviderTimeout) and (
                    streaming or self._clock() - started < plan.speed.p99):
                # Cut short by our own deadline: says nothing about the provider. A
                # streaming call that went silent raised ProviderStalled instead
                breaker.end_trial()
            elif isinstance(exc, AccountFailure):
                breaker.trip_account(name)
            elif exc.retryable:
                breaker.record_failure()
            elif breaker.state == "half_open":
                # The provider answered, so it is up; a bad request or bad reply says
                # nothing about its health. End a half-open trial as healthy.
                breaker.record_success()
            raise
        if not streaming and self._clock() - started >= plan.speed.p99:
            breaker.record_failure()  # slow: still running at p99
        else:
            breaker.record_success()
        return result

    async def _race(self, route: Route, plan: CallPlan, call: dict[str, Any], hold: Any | None,
                    breaker: CircuitBreaker, record: Attempt) -> LLMResult:
        race = _Race()
        self._backups.note_call()
        streaming = _streams(route)
        watch = _Watch(self._clock())
        tasks = [asyncio.create_task(self._one(route, plan, call, hold, race, watch,
                                               record))]
        try:
            if plan.kind:
                wait = self._backups.threshold(plan.kind, plan.speed, streaming)
            else:
                wait = (plan.speed.first_p90 or plan.speed.p90) if streaming else plan.speed.p90
            done, _ = await asyncio.wait(tasks, timeout=wait)  # clock: model_backup
            # A streaming call that has answered is on its way: never back it up
            answered = streaming and watch.opened is not None
            if not done and not answered:
                # A slow call without a backup says why on the trace (Part E #39)
                backup = ("account_check" if plan.kind == CHECK_KIND
                          else await self._backup(route, plan, call, race)
                          if breaker.state == "closed" else "breaker_not_closed")
                if isinstance(backup, asyncio.Task):
                    tasks.append(backup)
                else:
                    _trace(plan).step("backup_skipped", outcome=backup, detail=plan.kind)
            pending = set(tasks)
            while pending:  # ends: each task's end
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.exception() is None:
                        race.usage = task.result().usage
                        return task.result()
            error = tasks[0].exception()  # all failed: the first call's error is reported
            assert error is not None
            raise error
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _backup(self, route: Route, plan: CallPlan, call: dict[str, Any],
                      race: _Race) -> asyncio.Task[LLMResult] | str:
        """The backup call's task, or why there is none."""
        name = route.provider.name
        if self._left(plan) < plan.speed.p50:
            return "no_time"
        if not self._scheduler.take_now(name, plan.principal):
            return "no_slot"
        try:
            hold = await self._reserve(plan, route.options)
        except OverBudget:
            self._scheduler.release(name, plan.principal)
            return "over_budget"
        if not self._backups.take(plan.kind):
            self._scheduler.release(name, plan.principal)
            await self._release(plan, hold)
            return "share_cap"
        return asyncio.create_task(self._one(route, plan, call, hold, race,
                                             _Watch(self._clock()),
                                             self._record(plan, route, "backup")))

    async def _one(self, route: Route, plan: CallPlan, call: dict[str, Any], hold: Any | None,
                   race: _Race, watch: _Watch, record: Attempt) -> LLMResult:
        """One provider call in a slot already taken: frees the slot, settles, and ends
        its record on the trace."""
        try:
            result = await self._call(route, plan, call, hold, race, watch, record)
        except BaseException as exc:
            _trace(plan).end(record, exc)
            raise
        _trace(plan).end(record, tokens=(result.usage.tokens_in, result.usage.tokens_out),
                       request_id=result.request_id)
        return result

    async def _call(self, route: Route, plan: CallPlan, call: dict[str, Any], hold: Any | None,
                    race: _Race, watch: _Watch, record: Attempt) -> LLMResult:
        name = route.provider.name
        started = watch.started = self._clock()
        record.sent_ms = _trace(plan).ms()
        streaming = _streams(route)
        options = route.options
        outcome = "keep"  # timed out, cancelled or unparsable: usage unknown
        usage: Usage | None = None

        def speed_sample() -> float:
            # Streaming: time to the headers, the wait that backups key on (D100)
            end = watch.opened if streaming and watch.opened else self._clock()
            return end - started

        try:
            left = self._left(plan)
            if left <= 0:
                outcome = "release"
                raise ProviderTimeout("no time left", name, cause="no_time_left")
            options = replace(route.options, timeout_s=left)
            try:
                request = route.provider.generate(
                    call["messages"], options=options, system=call["system"],
                    tools=call["tools"], schema=call["schema"],
                    progress=self._progress(watch, record, _trace(plan)) if streaming
                    else None,
                    opened=self._opened(watch, record, _trace(plan)))
                if streaming:
                    result = await self._watched(request, watch, name, plan.deadline)
                else:
                    async with asyncio.timeout(left):  # clock: model_non_streaming_total
                        result = await request
            except TimeoutError:
                raise ProviderTimeout("deadline reached", name,
                                      cause="deadline_waiting") from None
            except _NOT_BILLED:
                outcome = "release"
                raise
            except asyncio.CancelledError:
                if plan.kind:
                    self._backups.record_time(plan.kind, speed_sample())
                raise
            outcome, usage = "settle", result.usage
            if plan.kind:
                self._backups.record_time(plan.kind, speed_sample())
            return result
        finally:
            self._scheduler.release(name, plan.principal, held_s=self._clock() - started)
            if outcome == "keep" and race.usage is not None:
                # Lost the race: the same request, so the winner's usage is the best
                # estimate of what this one was billed (Part E #32)
                outcome, usage = "settle", race.usage
            # Shielded: a call cancelled while it settles (the race ends while a
            # timed-out call is keeping its hold) would leave the hold reserved for the
            # rest of the period (break suite, Part E #59)
            account = asyncio.ensure_future(self._account(plan, hold, options, outcome, usage))
            _settling.add(account)
            account.add_done_callback(_settling.discard)
            await asyncio.shield(account)

    def _progress(self, watch: _Watch, record: Attempt,
                  trace: Trace) -> Callable[[bool], None]:
        def on_event(output: bool) -> None:
            now = self._clock()
            watch.last_event = now
            if watch.opened is None:  # a provider that reports no headers: the first event
                watch.opened = now
                watch.answered.set()
            if output and watch.first_output is None:
                watch.first_output = now
                record.first_output_ms = trace.ms()
        return on_event

    def _opened(self, watch: _Watch, record: Attempt,
                trace: Trace) -> Callable[[str | None], None]:
        def on_open(request_id: str | None) -> None:
            watch.opened = watch.last_event = self._clock()
            watch.answered.set()
            record.opened_ms = trace.ms()
            record.request_id = request_id
        return on_open

    @staticmethod
    def _record(plan: CallPlan, route: Route, role: Role) -> Attempt:
        return _trace(plan).attempt(plan.kind, route.provider.name, route.options.model, role)

    async def _watched(self, request: Awaitable[LLMResult], watch: _Watch, name: str,
                       deadline: float) -> LLMResult:
        """Await a streaming call, failing it when it goes silent (Part E #35): before its
        headers at STALL_FIRST_S or its deadline, after them on a gap between events."""
        task = asyncio.ensure_future(request)
        try:
            while True:  # ends: the call's end, model_headers_wait or model_gap
                if watch.last_event is None:  # set with opened
                    silent_until = min(watch.started + self._stall_first_s, deadline)
                else:
                    silent_until = watch.last_event + self._stall_gap_s
                wait = silent_until - self._clock()
                if wait <= 0:
                    if watch.last_event is not None:
                        raise ProviderStalled("stalled: events stopped", name,
                                              cause="output_stopped")
                    if silent_until == deadline:
                        raise ProviderTimeout("deadline reached", name,
                                              cause="deadline_waiting")
                    raise ProviderStalled("stalled: no headers", name, cause="no_headers")
                # Before the headers, their arrival wakes the watcher for the gap rule
                answered = (None if watch.last_event is not None
                            else asyncio.ensure_future(watch.answered.wait()))
                waiting: set[asyncio.Future[Any]] = {task, *([answered] if answered else [])}
                try:
                    done, _ = await asyncio.wait(  # clock: model_headers_wait
                        waiting, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    if answered is not None:
                        answered.cancel()
                if task in done:
                    return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _reserve(self, plan: CallPlan, options: GenerateOptions) -> Any | None:
        if plan.meter is None:
            return None
        hold = await plan.meter.reserve(options)
        if hold is None:
            raise OverBudget("a spend cap has no room for this call", "")
        return hold

    async def _release(self, plan: CallPlan, hold: Any | None) -> None:
        if plan.meter is not None and hold is not None:
            await plan.meter.release(hold)

    async def _keep(self, plan: CallPlan, hold: Any | None) -> None:
        if plan.meter is not None and hold is not None:
            await plan.meter.keep(hold)

    async def _account(self, plan: CallPlan, hold: Any | None, options: GenerateOptions,
                       outcome: str, usage: Usage | None) -> None:
        """A call's hold, settled at its usage, kept at its maximum or released."""
        if (outcome == "settle" and usage is not None and plan.meter is not None
                and hold is not None):
            await plan.meter.settle(hold, options, usage)
        elif outcome in ("keep", "settle"):  # settled without a usage: spent at the maximum
            await self._keep(plan, hold)
        elif outcome == "release":
            await self._release(plan, hold)


def _trace(plan: CallPlan) -> Trace:
    assert plan.trace is not None  # generate() gives every plan its trace
    return plan.trace


def _streams(route: Route) -> bool:
    return bool(getattr(route.provider, "streams", False))
