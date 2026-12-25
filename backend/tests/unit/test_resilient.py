"""ResilientProvider: deadlines, backup calls, retries, fallback and the circuit breaker
(Plan C.9, Part E #28). Retry rules run on a fake clock; the breaker and the backup cap
on counts; deadlines and backup calls on real time with small speeds. The provider is the
FakeProvider."""

import asyncio
import time

import pytest

from app.agents.schemas import MentalReply
from app.config.speeds import Speed
from app.providers import (
    AccountFailure,
    Backups,
    BadRequest,
    Breakers,
    CallPlan,
    FairScheduler,
    FakeProvider,
    GenerateOptions,
    MalformedOutput,
    NoCapacity,
    OverBudget,
    ProviderStalled,
    ProviderTimeout,
    ProviderUnavailable,
    RateLimited,
    ResilientProvider,
    Route,
    Turn,
)
from app.providers import resilient as rs
from app.providers.fake import Held, Slow, Stream, reply

pytestmark = pytest.mark.unit

OK = reply(MentalReply(kind="answer", summary="ok", items=[], notes=[], source_ids=[],
                       follow_up=None, risk_flag=False))
BACKUP_OK = reply(MentalReply(kind="answer", summary="backup", items=[], notes=[],
                              source_ids=[], follow_up=None, risk_flag=False))
MSG = [Turn("user", "hi")]
# Fake-clock tests: calls are instant, so p90 is never reached
SLOW_SPEED = Speed(p50=3.0, p90=60.0, p95=8.0, p99=120.0)
# Real-time tests
FAST = Speed(p50=0.05, p90=0.1, p95=0.15, p99=0.3)
SLOTS = {"openai": 24, "second": 4, "tavily": 4}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Meter:
    """Records every budget step; refuses reservations once `room` runs out."""

    def __init__(self, room: int = 100):
        self.room = room
        self.log: list[tuple[str, int]] = []
        self.usages: list = []
        self._n = 0

    async def reserve(self, options):
        if self.room == 0:
            return None
        self.room -= 1
        self._n += 1
        self.log.append(("reserve", self._n))
        return self._n

    async def settle(self, hold, options, usage):
        self.log.append(("settle", hold))
        self.usages.append(usage)

    async def keep(self, hold):
        self.log.append(("keep", hold))

    async def release(self, hold):
        self.log.append(("release", hold))

    def ends(self) -> list[str]:
        return sorted(step for step, _ in self.log if step != "reserve")


def _make(primary_script, fallback_script=None, *, clock=None, breakers=None,
          scheduler=None, real_time=False, backups=None):
    clock = clock or (time.monotonic if real_time else Clock())
    sleeps: list[float] = []

    async def sleep(seconds):  # clock: test_fake_clock
        sleeps.append(seconds)
        clock.now += seconds

    primary = FakeProvider(list(primary_script), name="openai")
    fallback = FakeProvider(list(fallback_script or []), name="second")
    opts = GenerateOptions(model="m", max_output_tokens=100)
    rp = ResilientProvider(
        Route(primary, opts),
        Route(fallback, GenerateOptions(model="fallback-m", max_output_tokens=100))
        if fallback_script is not None else None,
        breakers or Breakers(),
        scheduler=scheduler or FairScheduler(SLOTS, global_slots=24, clock=clock),
        backups=backups,
        sleep=asyncio.sleep if real_time else sleep, clock=clock,
    )
    return rp, primary, fallback, sleeps, clock


def _plan(clock, left=25.0, speed=SLOW_SPEED, meter=None, principal="p", kind=""):
    return CallPlan(deadline=clock() + left, speed=speed, principal=principal, meter=meter,
                    kind=kind)


# --- Retries and fallback ---


@pytest.mark.parametrize("error", [RateLimited("429"), ProviderUnavailable("503"),
                                   ProviderTimeout("timeout")])
async def test_retries_retryable_errors_once_at_once(error):
    rp, primary, _, sleeps, clock = _make([error, OK])
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    assert len(primary.calls) == 2 and sleeps == []  # no wait of our own (R24)


async def test_a_retry_after_is_honoured_in_full():
    rp, _, _, sleeps, clock = _make([RateLimited("429", retry_after=10.0), OK])
    await rp.generate(MSG, plan=_plan(clock, left=40))
    assert sleeps == [10.0]


async def test_a_retry_or_the_fallback_tells_the_person_it_is_still_working():
    """E097 #4: the step goes when a retry or the fallback starts, not on a timer."""
    from app.observability.tracer import Trace

    rp, _, _, _, clock = _make([ProviderUnavailable("503"), ProviderUnavailable("503")],
                               [OK])
    trace = Trace("t", clock)
    plan = CallPlan(deadline=clock() + 25, speed=SLOW_SPEED, principal="p", trace=trace,
                    kind="physical")
    await rp.generate(MSG, plan=plan)
    assert [(s.name, s.outcome, s.detail) for s in trace.steps] == [
        ("still_working", "retry", "physical"), ("still_working", "fallback", "physical")]


async def test_a_retry_after_longer_than_the_time_left_gives_the_route_up_at_once():
    # A provider's free tier asked for 34-53 s (Part D); 25 s left can't fit that
    rp, primary, fallback, sleeps, clock = _make([RateLimited("429", retry_after=40.0)], [OK])
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    assert len(primary.calls) == 1 and len(fallback.calls) == 1 and sleeps == []
    rp, primary, _, sleeps, clock = _make([RateLimited("429", retry_after=40.0), OK])
    with pytest.raises(RateLimited):
        await rp.generate(MSG, plan=_plan(clock))
    assert len(primary.calls) == 1 and sleeps == []


async def test_no_retry_unless_the_p95_plus_overshoot_is_left_after_the_wait():
    speed = Speed(p50=3.0, p90=60.0, p95=8.0, p99=120.0)
    # 8.5 s needed: 8.6 s left is enough, 8.4 s is not; with a 2 s Retry-After, 10.6 s
    rp, primary, _, sleeps, clock = _make([ProviderUnavailable("503"), OK])
    await rp.generate(MSG, plan=_plan(clock, left=8.6, speed=speed))
    assert len(primary.calls) == 2
    rp, primary, _, sleeps, clock = _make([ProviderUnavailable("503"), OK])
    with pytest.raises(ProviderUnavailable):
        await rp.generate(MSG, plan=_plan(clock, left=8.4, speed=speed))
    assert len(primary.calls) == 1 and sleeps == []
    rp, primary, _, sleeps, clock = _make([RateLimited("429", retry_after=2.0), OK])
    with pytest.raises(RateLimited):
        await rp.generate(MSG, plan=_plan(clock, left=10.4, speed=speed))
    assert len(primary.calls) == 1 and sleeps == []


async def test_at_most_one_retry_then_fallback():
    rp, primary, fallback, _, clock = _make([ProviderUnavailable("x")] * 2, [OK])
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    assert len(primary.calls) == 2 and len(fallback.calls) == 1
    assert fallback.calls[0].options.model == "fallback-m"


async def test_both_routes_fail_raises_the_last_error():
    rp, _, fallback, _, clock = _make([ProviderUnavailable("p")] * 2, [ProviderTimeout("f")] * 2)
    with pytest.raises(ProviderTimeout):
        await rp.generate(MSG, plan=_plan(clock))
    assert len(fallback.calls) == 2


@pytest.mark.parametrize("error", [BadRequest("400"), MalformedOutput("bad json")])
async def test_non_retryable_errors_are_raised_at_once(error):
    rp, primary, fallback, sleeps, clock = _make([error], [OK])
    with pytest.raises(type(error)):
        await rp.generate(MSG, plan=_plan(clock))
    assert len(primary.calls) == 1 and fallback.calls == [] and sleeps == []


# --- Deadlines ---


async def test_no_time_left_means_no_call():
    rp, primary, _, _, clock = _make([OK])
    with pytest.raises(ProviderTimeout):
        await rp.generate(MSG, plan=_plan(clock, left=0))
    assert primary.calls == []


async def test_a_hung_call_ends_at_its_deadline_not_the_sdk_timeout():
    rp, primary, _, _, clock = _make([Slow(10, OK)], real_time=True)
    began = time.monotonic()
    with pytest.raises(ProviderTimeout):
        await rp.generate(MSG, plan=_plan(clock, left=0.2, speed=Speed(0.05, 1, 1, 1)))
    assert time.monotonic() - began < 2  # the deadline, far from the call's own 10 s
    # The SDK is given the time left, not the old fixed 25 s
    assert 0 < primary.calls[0].options.timeout_s <= 0.2


# --- Backup calls ---


async def test_a_slow_call_gets_a_backup_and_the_first_reply_wins():
    meter = Meter()
    rp, primary, _, _, clock = _make([Slow(5, OK), BACKUP_OK], real_time=True)
    began = time.monotonic()
    result = await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST, meter=meter))
    took = time.monotonic() - began
    assert result.parsed == BACKUP_OK.parsed and len(primary.calls) == 2
    # Not before p90, when the backup starts; far from the primary's 5 s (the reply above
    # already shows which call won)
    assert FAST.p90 <= took < 2
    # Both settle at the winner's usage: the cancelled call ran the same request
    assert meter.ends() == ["settle", "settle"]
    assert meter.usages == [BACKUP_OK.usage, BACKUP_OK.usage]
    assert rp._scheduler.in_use("openai") == 0


class SlowMeter(Meter):
    """A database that takes a while to keep a hold."""

    def __init__(self):
        super().__init__()
        self.kept = asyncio.Event()

    async def keep(self, hold):
        try:
            await asyncio.sleep(0.2)  # clock: test_slow_peer
            await super().keep(hold)
        finally:  # a cancelled write ends the wait too, and the test fails on what it kept
            self.kept.set()


async def test_a_call_still_keeping_its_hold_when_the_race_ends_keeps_it():
    """Break suite seed 101 (Part E #59): the first call fails (usage unknown, so its
    hold is kept), the backup wins while that is still being written, and ending the
    race cancelled the write: the hold stayed reserved for the rest of the period."""
    meter = SlowMeter()
    rp, _, _, _, clock = _make([Slow(0.15, ProviderStalled("silent")),
                                Slow(0.1, BACKUP_OK)], real_time=True)
    result = await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST, meter=meter))
    assert result.parsed == BACKUP_OK.parsed
    await meter.kept.wait()  # the kept hold lands after the reply
    assert meter.ends() == ["keep", "settle"]


async def test_a_call_faster_than_p90_gets_no_backup():
    rp, primary, _, _, clock = _make([Slow(0.02, OK)], real_time=True)
    await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST))
    assert len(primary.calls) == 1


async def test_no_backup_without_a_free_slot():
    one = FairScheduler({"openai": 1, "second": 1, "tavily": 1}, global_slots=1)
    rp, primary, _, _, clock = _make([Slow(0.2, OK)], scheduler=one, real_time=True)
    assert (await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST))).parsed == OK.parsed
    assert len(primary.calls) == 1


async def test_no_backup_for_a_half_open_trial():
    breakers = Breakers()
    breaker = breakers["openai"]
    for _ in range(5):
        breaker.record_failure()
    rp, primary, _, _, clock = _make([Slow(0.2, OK)], breakers=breakers, real_time=True)
    assert (await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST))).parsed == OK.parsed
    assert len(primary.calls) == 1 and breaker.state == "closed"


async def test_no_backup_when_the_budget_has_no_room_for_it():
    meter = Meter(room=1)
    rp, primary, _, _, clock = _make([Slow(0.2, OK)], real_time=True)
    result = await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST, meter=meter))
    assert result.parsed == OK.parsed and len(primary.calls) == 1
    assert meter.ends() == ["settle"] and rp._scheduler.in_use("openai") == 0


async def test_no_backup_with_less_than_the_p50_left():
    speed = Speed(p50=0.5, p90=0.1, p95=0.15, p99=1)
    rp, primary, _, _, clock = _make([Slow(0.2, OK)], real_time=True)
    await rp.generate(MSG, plan=_plan(clock, left=0.55, speed=speed))
    assert len(primary.calls) == 1


async def test_a_failed_backup_leaves_the_slow_call_running():
    rp, primary, _, _, clock = _make([Slow(0.25, OK), ProviderUnavailable("503")],
                                     real_time=True)
    assert (await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST))).parsed == OK.parsed
    assert len(primary.calls) == 2


async def test_when_both_fail_the_first_calls_error_is_raised():
    rp, primary, _, _, clock = _make(
        [Slow(0.3, BadRequest("first")), Slow(0.05, MalformedOutput("backup"))], real_time=True)
    with pytest.raises(BadRequest):
        await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST))


async def test_cancelling_the_request_cancels_both_calls_and_frees_their_slots():
    meter = Meter()
    first, backup = Held(OK), Held(OK)
    rp, primary, _, _, clock = _make([first, backup], real_time=True)
    task = asyncio.create_task(rp.generate(MSG, plan=_plan(clock, left=10, speed=FAST,
                                                           meter=meter)))
    await backup.started.wait()
    assert len(primary.calls) == 2
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rp._scheduler.in_use("openai") == 0
    assert meter.ends() == ["keep", "keep"]  # both may have been billed


# --- Backups follow live speed and are capped (Part E #32) ---


async def test_the_backup_threshold_is_the_live_p90_once_there_are_enough_calls():
    backups = Backups()
    table = Speed(p50=0.05, p90=0.1, p95=0.15, p99=0.3)
    assert backups.threshold("physical", table) == 0.1
    for i in range(rs.SPEED_MIN_SAMPLES - 1):
        backups.record_time("physical", 1.0 + i / 100)
    assert backups.threshold("physical", table) == 0.1  # too few calls yet: the table
    backups.record_time("physical", 1.49)
    assert backups.threshold("physical", table) == pytest.approx(1.45)
    assert backups.threshold("mental", table) == 0.1  # each kind on its own
    for _ in range(rs.SPEED_WINDOW):
        backups.record_time("physical", 2.0)
    assert backups.threshold("physical", table) == 2.0  # only recent calls count


async def test_on_a_slow_day_the_backup_waits_for_the_days_own_p90():
    # 27 Oct's p90 sits at 28 Oct's median: the table would back up half the calls
    backups = Backups()
    for _ in range(rs.SPEED_MIN_SAMPLES):
        backups.record_time("physical", 0.3)
    rp, primary, _, _, clock = _make([Slow(0.2, OK)], real_time=True, backups=backups)
    await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST, kind="physical"))
    assert len(primary.calls) == 1  # past the table's 0.1 s, not past the live 0.3 s
    rp, primary, _, _, clock = _make([Slow(0.2, OK)], real_time=True)
    await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST, kind="physical"))
    assert len(primary.calls) == 2  # a fresh process uses the table


async def test_calls_record_their_times_and_cancelled_ones_too():
    backups = Backups()
    rp, _, _, _, clock = _make([Slow(0.02, OK), Slow(1, OK), Slow(0.02, OK)],
                               real_time=True, backups=backups)
    await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST, kind="nutrition"))
    await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST, kind="nutrition"))
    times = sorted(backups._times["nutrition"])
    assert len(times) == 3  # fast call, backup winner, cancelled slow call
    assert times[-1] >= FAST.p90  # the cancelled one, at its time so far


async def test_backups_are_capped_at_a_tenth_of_the_last_200_calls():
    backups = Backups()
    assert backups.take()  # at least one, even with little traffic
    assert not backups.take()
    for _ in range(20):
        backups.note_call()
    assert backups.take()  # 2 of 22 calls
    assert not backups.take()
    for _ in range(rs.BACKUP_CALLS):  # a count, not a minute (R24): the old ones have gone
        backups.note_call()
    assert backups.take()


async def test_the_routers_backups_go_over_the_cap():
    """R20 3-a: the turn waits on the router, and its backup costs about $0.0001."""
    backups = Backups()
    assert backups.take("nutrition")  # the one allowed
    assert not backups.take("nutrition")
    assert all(backups.take("router") for _ in range(5))
    assert not backups.take("physical")  # and they still count against the others


async def test_a_backup_over_the_cap_gives_back_its_slot_and_reservation():
    backups = Backups()
    assert backups.take()  # the one backup allowed is used
    meter = Meter()
    rp, primary, _, _, clock = _make([Slow(0.2, OK)], real_time=True, backups=backups)
    result = await rp.generate(MSG, plan=_plan(clock, left=3, speed=FAST, meter=meter))
    assert result.parsed == OK.parsed and len(primary.calls) == 1
    assert meter.ends() == ["release", "settle"] and rp._scheduler.in_use("openai") == 0



async def test_a_call_over_budget_doesnt_run():
    rp, primary, _, _, clock = _make([OK])
    with pytest.raises(OverBudget):
        await rp.generate(MSG, plan=_plan(clock, meter=Meter(room=0)))
    assert primary.calls == [] and rp._scheduler.in_use("openai") == 0


async def test_unbilled_errors_release_the_reservation_and_unknown_usage_keeps_it():
    meter = Meter()
    rp, _, _, _, clock = _make([RateLimited("429"), ProviderTimeout("t")],
                               [ProviderUnavailable("503"), MalformedOutput("bad")])
    with pytest.raises(MalformedOutput):
        await rp.generate(MSG, plan=_plan(clock, meter=meter))
    # 429 and 503 weren't billed; the timeout and the unparsable reply may have been
    assert meter.ends() == ["keep", "keep", "release", "release"]


async def test_a_shed_call_releases_its_reservation():
    full = FairScheduler({"openai": 1, "second": 1, "tavily": 1}, global_slots=1)
    full._take("openai", "someone")
    meter = Meter()
    rp, primary, _, _, clock = _make([OK], scheduler=full)
    with pytest.raises(NoCapacity):
        await rp.generate(MSG, plan=_plan(clock, left=5, meter=meter))  # p95 8 s: no time
    assert primary.calls == [] and meter.ends() == ["release"]


# --- Circuit breaker ---


async def test_breaker_opens_after_five_bad_calls_in_a_row():
    breakers = Breakers()
    for script in ([ProviderUnavailable("x")] * 2, [ProviderUnavailable("x")] * 2):
        rp, _, _, _, clock = _make(script, breakers=breakers)
        with pytest.raises(ProviderUnavailable):
            await rp.generate(MSG, plan=_plan(clock))
    rp, primary, _, _, clock = _make([ProviderUnavailable("x"), OK], breakers=breakers)
    with pytest.raises(ProviderUnavailable):
        await rp.generate(MSG, plan=_plan(clock))  # the 5th failure opens it: no retry
    assert breakers["openai"].state == "open" and len(primary.calls) == 1
    # The next call is the trial: no wait (R24, E097 #8); it answers, so the breaker closes
    rp, primary, _, _, clock = _make([OK], breakers=breakers)
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    assert breakers["openai"].state == "closed" and len(primary.calls) == 1


async def test_while_the_trial_runs_other_calls_fail_fast_and_go_to_the_fallback():
    breakers = Breakers()
    for _ in range(5):
        breakers["openai"].record_failure()
    assert breakers["openai"].allow()  # another request's trial
    rp, primary, fallback, _, clock = _make([OK], [OK], breakers=breakers)
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    assert primary.calls == [] and len(fallback.calls) == 1


async def test_a_few_bad_calls_among_many_good_ones_dont_open_the_breaker():
    # 1% of healthy calls pass p99: at 350 calls a minute that is 3-4 slow calls
    breaker = Breakers()["openai"]
    for i in range(350):
        breaker.record_failure() if i % 50 == 0 else breaker.record_success()
    for _ in range(4):
        breaker.record_failure()
    assert breaker.state == "closed"


async def test_a_good_call_starts_the_count_again():
    breaker = Breakers()["openai"]
    for _ in range(4):
        breaker.record_failure()
    breaker.record_success()
    for _ in range(4):
        breaker.record_failure()
    assert breaker.state == "closed"
    breaker.record_failure()
    assert breaker.state == "open"


async def test_a_slow_success_counts_as_bad():
    breakers = Breakers()
    speed = Speed(p50=0.01, p90=10, p95=0.02, p99=0.05)
    rp, _, _, _, clock = _make([Slow(0.06, OK)] * 5, breakers=breakers, real_time=True)
    for _ in range(5):
        assert (await rp.generate(MSG, plan=_plan(clock, left=3, speed=speed))).parsed
    assert breakers["openai"].state == "open"


async def test_our_own_short_deadlines_dont_count_against_the_provider():
    # Live, 28 Oct 2026: five calls cut at 0.5-3 s deadlines opened the breaker.
    # Fake clock: the cut still comes from the real 0.05 s timeout, but the time the breaker
    # judges is the clock's, always under p99; a stalled CI runner had made one 438 ms (PR #54)
    breakers = Breakers()
    # 12 steps: a stall past p90 starts a backup call, which needs a step of its own
    rp, _, _, _, clock = _make([Slow(1, OK)] * 12, breakers=breakers)
    for _ in range(6):
        with pytest.raises(ProviderTimeout):
            await rp.generate(MSG, plan=_plan(clock, left=0.05, speed=FAST))
    assert breakers["openai"].state == "closed" and breakers["openai"].bad_in_a_row == 0


async def test_a_timeout_after_the_p99_counts_as_bad():
    breakers = Breakers()
    speed = Speed(p50=0.01, p90=10, p95=0.01, p99=0.04)
    rp, _, _, _, clock = _make([Slow(1, OK)] * 5, breakers=breakers, real_time=True)
    for _ in range(5):
        with pytest.raises(ProviderTimeout):
            await rp.generate(MSG, plan=_plan(clock, left=0.05, speed=speed))
    assert breakers["openai"].state == "open"


async def test_one_trial_at_a_time_then_close_or_reopen():
    breaker = Breakers()["openai"]
    for _ in range(5):
        breaker.record_failure()
    assert breaker.state == "open" and not breaker.refusing()  # admission lets one in
    assert breaker.allow() and breaker.state == "half_open"
    assert breaker.refusing() and not breaker.allow()  # only one trial at a time
    breaker.record_failure()
    assert breaker.state == "open"
    assert breaker.allow()
    breaker.record_success()
    assert breaker.state == "closed" and breaker.allow() and not breaker.refusing()


async def test_half_open_trial_succeeds_through_the_provider():
    breakers = Breakers()
    for _ in range(5):
        breakers["openai"].record_failure()
    rp, _, _, _, clock = _make([OK], breakers=breakers)
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    assert breakers["openai"].state == "closed"


async def test_a_trial_that_never_ran_lets_the_next_call_try():
    breakers = Breakers()
    for _ in range(5):
        breakers["openai"].record_failure()
    rp, primary, _, _, clock = _make([OK], breakers=breakers)
    with pytest.raises(OverBudget):
        await rp.generate(MSG, plan=_plan(clock, meter=Meter(room=0)))
    assert primary.calls == [] and breakers["openai"].state == "open"
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    assert breakers["openai"].state == "closed"


async def test_breakers_are_per_provider():
    breakers = Breakers()
    for _ in range(5):
        breakers["openai"].record_failure()
    assert breakers["openai"].state == "open" and breakers["second"].state == "closed"


# --- Streaming calls: the header wait, the gap rule and header backups (Part E #35, D100) ---
# Real time, small limits: no headers for 0.2 s, or a 0.1 s gap between events after
# them, is a stall

STREAM_SPEED = Speed(p50=0.05, p90=1.0, p95=0.15, p99=0.3, first_p90=0.1)
# Backups only after the stall limit, so a stall is seen as a stall
NO_BACKUP = Speed(p50=0.05, p90=1.0, p95=0.15, p99=0.3, first_p90=10.0)


def _streaming(script, breakers=None, backups=None, stall_first_s=0.2, request_id=None):
    primary = FakeProvider(list(script), name="openai", streams=True, request_id=request_id)
    rp = ResilientProvider(
        Route(primary, GenerateOptions(model="m", max_output_tokens=100)), None,
        breakers or Breakers(), scheduler=FairScheduler(SLOTS, global_slots=24),
        backups=backups, stall_first_s=stall_first_s, stall_gap_s=0.1)
    return rp, primary


def _stream_plan(left=3.0, meter=None, kind="", speed=STREAM_SPEED):
    return CallPlan(deadline=time.monotonic() + left, speed=speed, principal="p",
                    meter=meter, kind=kind)


async def test_a_long_reply_that_keeps_writing_is_not_cut():
    # 30 pieces 0.03 s apart: 0.9 s in all, three times the p99, never silent for 0.1 s
    rp, primary = _streaming([Stream((0.03,) * 30, OK)])
    result = await rp.generate(MSG, plan=_stream_plan())
    assert result.parsed == OK.parsed and len(primary.calls) == 1


async def test_a_long_streaming_reply_is_healthy_for_the_breaker():
    breakers = Breakers()
    for _ in range(4):
        breakers["openai"].record_failure()
    rp, _ = _streaming([Stream((0.03,) * 15, OK)], breakers=breakers)
    await rp.generate(MSG, plan=_stream_plan())
    assert breakers["openai"].bad_in_a_row == 0  # good, though past p99


async def test_no_headers_is_a_stall_and_is_retried():
    meter = Meter()
    rp, primary = _streaming([Stream((), OK, silent=5), Stream((0.01,), OK)],
                             request_id="req")
    began = time.monotonic()
    result = await rp.generate(MSG, plan=_stream_plan(meter=meter, speed=NO_BACKUP))
    assert result.parsed == OK.parsed and len(primary.calls) == 2
    assert 0.2 <= time.monotonic() - began < 1.0
    assert meter.ends() == ["keep", "settle"]  # the stalled call's usage is unknown


async def test_events_that_stop_are_a_stall():
    rp, primary = _streaming([Stream((0.02, 0.02, 5.0), OK)] * 2)
    with pytest.raises(ProviderStalled, match="events stopped"):
        await rp.generate(MSG, plan=_stream_plan(left=1.5, speed=NO_BACKUP))
    assert rp._scheduler.in_use("openai") == 0


async def test_after_the_headers_the_gap_rule_applies_before_any_output():
    # Headers at once, then nothing: a call that answered and went quiet stalls at the
    # gap (0.1 s), not at the header wait (2 s)
    rp, _ = _streaming([Stream((5.0,), OK)] * 2, stall_first_s=2.0, request_id="req")
    began = time.monotonic()
    with pytest.raises(ProviderStalled, match="events stopped"):
        await rp.generate(MSG, plan=_stream_plan(speed=NO_BACKUP))
    assert time.monotonic() - began < 1.0


async def test_a_stall_is_bad_for_the_breaker():
    breakers = Breakers()
    rp, _ = _streaming([Stream((), OK, silent=5)] * 2, breakers=breakers)
    with pytest.raises(ProviderStalled):
        await rp.generate(MSG, plan=_stream_plan(left=0.6, speed=NO_BACKUP))
    assert breakers["openai"].bad_in_a_row >= 1


async def test_the_deadline_never_cuts_a_call_that_has_answered():
    """E097 #6: a reply still writing at its deadline finishes."""
    breakers = Breakers()
    rp, primary = _streaming([Stream((0.03,) * 30, OK)], breakers=breakers)
    result = await rp.generate(MSG, plan=_stream_plan(left=0.3))
    assert result.parsed == OK.parsed and len(primary.calls) == 1


async def test_the_deadline_ends_the_wait_for_headers_without_blaming_the_provider():
    breakers = Breakers()
    rp, _ = _streaming([Stream((), OK, silent=5)], breakers=breakers, stall_first_s=2.0)
    began = time.monotonic()
    with pytest.raises(ProviderTimeout) as caught:
        await rp.generate(MSG, plan=_stream_plan(left=0.1, speed=NO_BACKUP))
    assert caught.value.cause == "deadline_waiting" and time.monotonic() - began < 1.0
    assert breakers["openai"].bad_in_a_row == 0 and breakers["openai"].state == "closed"


async def test_a_slow_start_gets_a_backup_call():
    # No headers by first_p90 (0.1 s): the backup (from 0.1 s) beats the primary (1.05 s). A
    # stall limit of 2 s keeps the primary a slow start, not a stall, with room for a slow
    # machine between the two
    rp, primary = _streaming([Stream((0.05,), OK, silent=1.0), Stream((0.01,), BACKUP_OK)],
                             stall_first_s=2.0, request_id="req")
    began = time.monotonic()
    result = await rp.generate(MSG, plan=_stream_plan())
    assert result.parsed == BACKUP_OK.parsed and len(primary.calls) == 2
    assert time.monotonic() - began < 0.6


async def test_events_without_output_keep_a_call_alive():
    # D100: after the headers events keep coming while the model thinks; any event counts
    rp, primary = _streaming([Stream((0.05,) * 20, OK, output=False)])
    result = await rp.generate(MSG, plan=_stream_plan(speed=NO_BACKUP))
    assert result.parsed == OK.parsed and len(primary.calls) == 1


async def test_a_call_that_has_answered_gets_no_backup():
    # Headers at once, first event at 0.08 s, finishing at 0.5 s: past the first_p90, but
    # on its way
    rp, primary = _streaming([Stream((0.08,) + (0.05,) * 9, OK), BACKUP_OK], request_id="req")
    result = await rp.generate(MSG, plan=_stream_plan())
    assert result.parsed == OK.parsed and len(primary.calls) == 1


async def test_backups_learn_the_time_to_the_headers():
    backups = Backups()
    rp, _ = _streaming([Stream((0.08,) + (0.02,) * 5, OK, silent=0.03)], backups=backups,
                       request_id="req")
    await rp.generate(MSG, plan=_stream_plan(kind="physical"))
    (sample,) = backups._times["physical"]
    assert 0.03 <= sample < 0.1  # the headers, not the first event (0.11 s) or the end


async def test_the_streaming_threshold_falls_back_to_the_p90():
    assert Backups().threshold("x", Speed(1, 2, 3, 4), streaming=True) == 2
    assert Backups().threshold("x", Speed(1, 2, 3, 4, first_p90=0.5), streaming=True) == 0.5
    assert Backups().threshold("x", Speed(1, 2, 3, 4, first_p90=0.5)) == 2


# --- Account failures (failure library, Part E #55) ---


async def test_an_account_failure_opens_the_breaker_at_once_and_alerts(caplog):
    breakers = Breakers()
    rp, primary, _, sleeps, clock = _make(
        [AccountFailure("no credit", "openai", status=429), OK], breakers=breakers)
    with caplog.at_level("ERROR"), pytest.raises(AccountFailure):
        await rp.generate(MSG, plan=_plan(clock))
    assert len(primary.calls) == 1 and sleeps == []  # not retried
    breaker = breakers["openai"]
    assert (breaker.state, breaker.account) == ("open", True)
    assert [r.message for r in caplog.records if "ALERT" in r.message] == [
        "ALERT provider_account: openai refused our account (key or credit); each request "
        "tries it once until it answers"]
    # While another request's trial runs, a call fails fast as an account failure, so the
    # person is told so
    assert breaker.allow()
    rp2, primary2, _, _, _ = _make([OK], clock=clock, breakers=breakers)
    with pytest.raises(AccountFailure) as caught:
        await rp2.generate(MSG, plan=_plan(clock))
    assert caught.value.cause == "circuit_open" and primary2.calls == []


async def test_an_account_failure_still_tries_the_fallback():
    rp, primary, fallback, _, clock = _make([AccountFailure("bad key", "openai", status=401)],
                                            [OK])
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    assert len(primary.calls) == 1 and len(fallback.calls) == 1


async def test_the_next_call_is_an_account_breakers_trial_and_a_good_one_closes_it(caplog):
    breaker = Breakers()["openai"]
    with caplog.at_level("ERROR"):
        breaker.trip_account("openai")
        breaker.trip_account("openai")  # already open: one alert, not two
    assert sum("ALERT" in r.message for r in caplog.records) == 1
    assert breaker.allow() is True  # a fixed key or a top-up is seen at the next request
    breaker.record_success()
    assert (breaker.state, breaker.account) == ("closed", False)
    assert not breaker.refusing()


async def test_the_fake_runs_a_slow_step_inside_a_streamed_one():
    # Slow inside Stream came out as the Slow itself, not its result (R12)
    events = []
    fake = FakeProvider([Stream((0.0,), Slow(0.0, OK))])
    result = await fake.generate([], options=GenerateOptions(model="m", max_output_tokens=100),
                                 progress=events.append)
    assert result.parsed == OK.parsed and events == [True]
