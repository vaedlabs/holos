"""LLM_MODE=fake's services answer whole chat turns through the real chat path and gate
(P5.7): what the browser tests rely on, checked without a browser."""

from types import SimpleNamespace

import pytest_asyncio

from app.data.state_store import StateStore
from app.orchestration.fake_mode import fake_services

from .test_admission import guest
from .test_chat import (
    _app,
    _events,
    _payload,
    _post,
    _settled,
    requests_finish,  # noqa: F401  (autouse: requests end before the DB is emptied)
)
from .test_writes import _writes_app

KNEE = {"condition_ids": ["knee_ligament_injury"], "allergen_tags": [], "diet_tags": [],
        "notes": ""}


@pytest_asyncio.fixture
async def store(async_engine):
    return StateStore(async_engine)


def _models(store):
    return SimpleNamespace(services=fake_services(store))


async def test_a_knee_plan_loses_its_squats_on_the_retry(store, async_engine):
    events = _events(await _post(_app(store, async_engine, _models(store)), await guest(store),
                                 _payload("Give me a leg workout for today", guest_history=[],
                                          guest_profile=KNEE)))
    assert events[-1][0] == "done"
    # The block is in the person's trace though the retry's plan passed (E083)
    assert [d["rule_id"] for d in events[-1][1]["trace"]["decisions"]] == ["EX-KNEE-01"]
    steps = [(d["name"], d.get("detail")) for n, d in events if n == "step"]
    assert ("gate", "block") in steps and ("retry", "blocked") in steps
    assert [d["item"]["catalogue_id"] for n, d in events if n == "item"] == ["glute_bridge"]


async def test_a_searched_meal_waits_for_confirm(store, async_engine):
    app = _writes_app(store, async_engine, _models(store))
    events = _events(await _post(app, await guest(store),
                                 _payload("I had a dal lunch, how much protein is in it?")))
    await _settled()
    assert [d["summary"].split(" · ")[0] for n, d in events if n == "pending_write"] == [
        "Lunch: Dal"]
    assert [s["url"] for n, d in events if n == "sources" for s in d["sources"]] == [
        "https://example.org/dal"]


async def test_anything_else_is_a_greeting(store, async_engine):
    events = _events(await _post(_app(store, async_engine, _models(store)), await guest(store),
                                 _payload("hello there")))
    said = "".join(d["chunk"] for n, d in events if n == "text")
    assert "What's on your mind?" in said and events[-1][0] == "done"
