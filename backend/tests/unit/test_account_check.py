"""The account check (R24 step 5.8, owner's 3a): the first request since startup, and the
trial of a breaker the account opened, first make one minimal call. A refused key or no
credit is the person's error at once; any answer closes the breaker and the request goes on."""

import asyncio

import pytest

from app.providers import (
    AccountFailure,
    BadRequest,
    Breakers,
    CallPlan,
    FairScheduler,
    FakeProvider,
    GenerateOptions,
    MalformedOutput,
    ProviderUnavailable,
    ResilientProvider,
    Route,
)
from app.providers.fake import Held
from app.providers.resilient import CHECK_KIND, CHECK_TOKENS

from .test_resilient import MSG, OK, SLOW_SPEED, Clock

pytestmark = pytest.mark.unit


def _make(script, *, unchecked=False, refused=False):
    clock = Clock()
    fake = FakeProvider(list(script), name="openai")
    breakers = Breakers()
    breaker = breakers["openai"]
    breaker.unchecked = unchecked
    if refused:
        breaker.trip_account("openai")
    rp = ResilientProvider(Route(fake, GenerateOptions(model="m", max_output_tokens=900)),
                           None, breakers, scheduler=FairScheduler({"openai": 4}, global_slots=4,
                                                                   clock=clock),
                           clock=clock)
    return rp, fake, breaker, clock


def _plan(clock):
    return CallPlan(deadline=clock() + 25, speed=SLOW_SPEED, principal="p", kind="physical")


async def test_the_first_request_since_startup_checks_the_account_first():
    rp, fake, breaker, clock = _make([OK, OK, OK], unchecked=True)
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    check, own = fake.calls
    assert check.options.max_output_tokens == CHECK_TOKENS and check.schema is None
    assert own.options.max_output_tokens == 900
    await rp.generate(MSG, plan=_plan(clock))
    assert len(fake.calls) == 3  # asked once, not on every request
    assert breaker.state == "closed" and not breaker.unchecked


@pytest.mark.parametrize("opened", ["unchecked", "refused"])
async def test_a_refused_account_is_the_persons_error_at_once(opened):
    rp, fake, breaker, clock = _make([AccountFailure("401", "openai")],
                                     unchecked=opened == "unchecked",
                                     refused=opened == "refused")
    with pytest.raises(AccountFailure):
        await rp.generate(MSG, plan=_plan(clock))
    assert len(fake.calls) == 1 and fake.calls[0].options.max_output_tokens == CHECK_TOKENS
    assert breaker.account and breaker.state == "open"


async def test_a_good_check_closes_a_breaker_the_account_opened_and_the_request_goes_on():
    rp, fake, breaker, clock = _make([OK, OK], refused=True)
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    assert len(fake.calls) == 2 and breaker.state == "closed" and not breaker.account


@pytest.mark.parametrize("answer", [MalformedOutput("truncated", "openai"),
                                    BadRequest("400", "openai")])
async def test_any_answer_to_the_check_means_the_account_was_taken(answer):
    rp, fake, breaker, clock = _make([answer, OK], refused=True)
    assert (await rp.generate(MSG, plan=_plan(clock))).parsed == OK.parsed
    assert breaker.state == "closed" and not breaker.account


async def test_a_check_that_finds_the_service_down_is_that_error():
    rp, fake, breaker, clock = _make([ProviderUnavailable("503", "openai")], refused=True)
    with pytest.raises(ProviderUnavailable):
        await rp.generate(MSG, plan=_plan(clock))
    assert len(fake.calls) == 1 and breaker.state == "open"


async def test_requests_during_the_check_are_refused_at_once():
    check = Held(OK)
    rp, fake, breaker, clock = _make([check, OK], refused=True)
    first = asyncio.create_task(rp.generate(MSG, plan=_plan(clock)))
    await check.started.wait()
    assert breaker.refusing()  # admission refuses before a request takes anything
    with pytest.raises(AccountFailure):  # one that got past admission: no second check
        await rp.generate(MSG, plan=_plan(clock))
    check.go.set()
    assert (await first).parsed == OK.parsed and len(fake.calls) == 2


@pytest.mark.parametrize("answer", [OK, AccountFailure("401", "openai")])
async def test_the_check_runs_alone_and_a_refusal_is_its_error(answer):
    rp, fake, breaker, clock = _make([answer], unchecked=True)
    if isinstance(answer, AccountFailure):
        with pytest.raises(AccountFailure):
            await rp.check_account(_plan(clock))
        assert breaker.account and breaker.state == "open"
    else:
        await rp.check_account(_plan(clock))
        assert breaker.state == "closed"
    assert len(fake.calls) == 1 and fake.calls[0].options.max_output_tokens == CHECK_TOKENS
    assert not breaker.unchecked


async def test_the_check_is_on_the_trace_and_keeps_its_own_speed():
    from app.observability.tracer import Trace

    rp, _, _, clock = _make([OK, OK], unchecked=True)
    trace = Trace("t", clock)
    plan = CallPlan(deadline=clock() + 25, speed=SLOW_SPEED, principal="p", kind="physical",
                    trace=trace)
    await rp.generate(MSG, plan=plan)
    assert [(a.call, a.role) for a in trace.attempts] == [(CHECK_KIND, "check"),
                                                          ("physical", "first")]
    assert CHECK_KIND in rp._backups._times and len(rp._backups._times["physical"]) == 1
