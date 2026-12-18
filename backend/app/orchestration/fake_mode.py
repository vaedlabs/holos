"""The models and the web search of LLM_MODE=fake (Plan C.9; P5.7): the browser tests run the
whole app, gate and all, with only the model's and the search's answers scripted. Nothing here
opens a connection or holds a key (Settings refuses a fake run that has one).

Each call is answered from the person's message and what the conversation already holds, so
a server can answer turns for hours. The browser tests' messages pick the script:

    "a leg workout ..."      the exercise coach: a plan with back squats, then, once the gate
                             sends it back (a knee injury), the same plan without them
    "... dal lunch ..."      the food coach: searches the web and logs the meal in one round,
                             so the entry waits for the person's Confirm (C.17)
    "... stress ..."         the mental coach: a breathing practice
    anything else            Holos's own short greeting
"""

from typing import Any

from pydantic import BaseModel

from app.agents.schemas import (
    ExerciseItem,
    MentalReply,
    NutritionReply,
    PhysicalReply,
    PracticeItem,
    RouterReply,
)
from app.agents.tools.web_search import WebSearch
from app.config.limits import PROVIDER_SLOTS
from app.data.state_store import StateStore
from app.providers import FairScheduler, FakeProvider, LLMResult, ToolCall, ToolResult, Usage
from app.providers.base import Turn
from app.providers.fake import FakeCall

from .services import Services, build_services

# What the agents send back to a coach whose reply the gate blocked (agents/base.py _gate)
BLOCKED = "Your reply was checked against the person's profile"
USAGE = Usage(900, 120)  # a real call's size, so the budget meter counts as it would
DAL = {"day": None, "name": "Dal", "ingredients": ["lentils"], "allergen_tags": [],
       "diet_tags": ["vegan"], "portion": "1 bowl", "calories": 230, "note": "",
       "protein_g": 12, "carbs_g": 35, "fat_g": 5}
RESULTS = [{"title": "Protein in dal", "url": "https://example.org/dal",
            "content": "Dal has about 9 g of protein per cooked cup."}]


class FakeSearchClient:
    """Tavily's `search`, answered with one fixed result and no network."""

    async def search(self, query: str, **kwargs: Any) -> dict[str, Any]:
        return {"results": RESULTS}


def _message(call: FakeCall) -> str:
    """The person's message: the last of their turns (history comes before it)."""
    said = [m.text for m in call.messages if isinstance(m, Turn) and m.role == "user"]
    return said[-1].lower() if said else ""


def _result(parsed: BaseModel | None = None, text: str | None = None,
            tool_calls: tuple[ToolCall, ...] = ()) -> LLMResult:
    return LLMResult(provider="fake", model="fake-model", parsed=parsed, usage=USAGE,
                     text=text if text is not None or parsed is None else parsed.model_dump_json(),
                     tool_calls=tool_calls)


def _route(message: str) -> LLMResult:
    if "workout" in message:
        agents = ["physical"]
    elif "lunch" in message:
        agents = ["nutrition"]
    elif "stress" in message:
        agents = ["mental"]
    else:
        return _result(RouterReply(kind="greeting", agents=[], reply=(
            "Hi! I can help with exercise, food and how you're feeling. What's on your mind?")))
    return _result(RouterReply(kind="coaching", agents=agents, reply=None))


def _exercise(cid: str) -> ExerciseItem:
    return ExerciseItem(day=None, catalogue_id=cid, sets=3, reps=10, duration_s=None,
                        intensity="low", note="")


def _physical(call: FakeCall) -> LLMResult:
    sent_back = any(isinstance(m, Turn) and m.role == "holos" and m.text.startswith(BLOCKED)
                    for m in call.messages)
    items = ["glute_bridge"] if sent_back else ["back_squat", "glute_bridge"]
    return _result(PhysicalReply(kind="plan", summary="Here is a leg workout for today.",
                                 items=[_exercise(c) for c in items], notes=[], source_ids=[],
                                 follow_up=None, risk_flag=False))


def _nutrition(call: FakeCall) -> LLMResult:
    searched = any(isinstance(m, ToolResult) for m in call.messages)
    if call.tools and not searched:
        return _result(tool_calls=(
            ToolCall("fake-1", "web_search", {"query": "protein in dal"}),
            ToolCall("fake-2", "log_meal", {"meal": "lunch", "foods": [DAL]})))
    return _result(NutritionReply(
        kind="log_ack", summary="Dal has about 9 g of protein per cooked cup, a good lunch.",
        items=[], notes=[], source_ids=["s1"] if searched else [], follow_up=None,
        risk_flag=False, photo_shows_food=None))


def _mental(call: FakeCall) -> LLMResult:
    return _result(MentalReply(kind="plan", summary="Try this when the stress builds.", items=[
        PracticeItem(day=None, catalogue_id="box_breathing", duration_min=5, note="")],
        notes=[], source_ids=[], follow_up=None, risk_flag=False))


def respond(call: FakeCall) -> LLMResult:
    if call.schema is RouterReply:
        return _route(_message(call))
    if call.schema is PhysicalReply:
        return _physical(call)
    if call.schema is NutritionReply:
        return _nutrition(call)
    if call.schema is MentalReply:
        return _mental(call)
    return _result(text="")  # the multi-coach summary: none, so each coach's reply stands


def fake_provider() -> FakeProvider:
    return FakeProvider(name="fake", respond=respond)


def fake_scheduler() -> FairScheduler:
    """OpenAI's slots, which the fake provider stands in for: queueing behaves as in a real run."""
    return FairScheduler(provider_slots={**PROVIDER_SLOTS, "fake": PROVIDER_SLOTS["openai"]})


def fake_search(store: StateStore | None) -> WebSearch:
    return WebSearch(FakeSearchClient(), store)


def fake_services(store: StateStore | None) -> Services:
    """What get_services builds when LLM_MODE=fake."""
    return build_services(fake_provider(), search=fake_search(store), scheduler=fake_scheduler())
