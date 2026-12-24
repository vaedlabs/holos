"""Pydantic models shared by the backend, the LLM providers and the frontend (Plan C.3, C.5, C.10).

Two kinds of model live here:

* LLM models (reply models, items, tool arguments) are sent to a provider as a
  JSON Schema. They follow the provider rules: every field required (null for
  missing), no unions other than nullable, no recursion, nesting depth at most 3,
  and every string has a max length.
* Backend and stream models (ChatPayload, stream events, TraceView, ...) are never
  sent to an LLM, so they may use unions and defaults.

Neither provider enforces string lengths in structured output (Plan Part D), so
`llm_json_schema()` moves each maxLength into the field description and Pydantic
enforces it when the reply is parsed.
"""

import copy
import operator
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from functools import reduce
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

from app.config.limits import GUEST_LOGS_SENT, IMPORT_LOG_ENTRIES, IMPORT_TURNS
from app.guardrails.loader import get_guardrails
from app.guardrails.types import OTHER_ACTIVITY, Allergen, Diet

CONTRACT_VERSION = 1

_catalogue = get_guardrails().catalogue

# Enums built from catalogue.yaml, so the model can only return known IDs
ExerciseId = StrEnum("ExerciseId", {i: i for i in _catalogue.exercise_ids})  # type: ignore[misc]  # members from the catalogue
# A log may also name an activity the catalogue doesn't have; a plan never (Part E #53)
LoggedExerciseId = StrEnum(  # type: ignore[misc]  # members from the catalogue
    "LoggedExerciseId", {i: i for i in [*_catalogue.exercise_ids, OTHER_ACTIVITY]})
PracticeId = StrEnum("PracticeId", {i: i for i in _catalogue.practice_ids})  # type: ignore[misc]  # members from the catalogue

ReplyKind = Literal["plan", "answer", "log_ack", "clarify"]
AgentName = Literal["physical", "nutrition", "mental"]
# What a turn was (C.15). coaching: the coaches in `agents` answer; every other kind is
# answered by the router's own reply, no coach (Part E #36)
TurnKind = Literal["coaching", "greeting", "meta", "off_topic", "unclear", "other_language"]
WriteKind = Literal["workout", "meal", "practice"]
MealType = Literal["breakfast", "lunch", "dinner", "snack"]
Intensity = Literal["low", "moderate", "high"]

# A short text: catalogue-style IDs and tags
_ID_PATTERN = r"^[a-z0-9_]+$"


class _LLMModel(BaseModel):
    """Base for models sent to an LLM: no extra fields, every field required."""

    model_config = ConfigDict(extra="forbid")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Items (C.3) ---

# A plan over several days labels each item with its day (owner, Part E #38): relative
# days, not dates. Grouped by it in the app; the gate checks every item as before
DAY = Field(max_length=16, description=(
    "Only in a plan over several days: the day or meal this item belongs to, for example "
    "'Mon', 'Day 2', 'Daily' or 'Tue lunch'; null otherwise."))


# Owner, 2 Nov 2026 (Part E #38): a marathon long run, a long ride or an Ironman day runs
# for hours; any other exercise at most 90 minutes. The ceiling only stops impossible
# numbers. Owner, 9 Nov 2026 (Part E #53): so do a cricket match, a round of golf or a
# day's skiing, and an activity the catalogue doesn't have.
LONG_IDS = frozenset({"walking", "brisk_walking", "hiking", "jogging", "running",
                      "long_distance_running", "cycling", "stationary_cycling",
                      "rowing_machine", "elliptical", "swimming", "cricket", "baseball",
                      "golf", "climbing", "skiing", "kayaking", "horse_riding",
                      OTHER_ACTIVITY})
DURATION_MAX_S = 5400  # clock: calendar
ENDURANCE_MAX_S = 86400  # clock: calendar
DURATION_RULE = ("Seconds. At most 5400 (90 minutes), except walking, hiking, jogging, "
                 "running, cycling, rowing, elliptical, swimming, cricket, baseball, "
                 "golf, climbing, skiing, kayaking, horse riding and other activities, "
                 "which may be longer.")


class ExerciseItem(_LLMModel):
    day: str | None = DAY
    catalogue_id: ExerciseId
    sets: int | None = Field(ge=1, le=10)
    reps: int | None = Field(ge=1, le=100)
    duration_s: int | None = Field(ge=1, le=ENDURANCE_MAX_S, description=DURATION_RULE)
    intensity: Intensity
    note: str = Field(max_length=120, description="At most 120 characters.")

    @model_validator(mode="after")
    def _duration_fits_the_exercise(self):
        _check_duration(self.catalogue_id, self.duration_s)
        return self


def _check_duration(catalogue_id: str, duration_s: int | None) -> None:
    if (duration_s or 0) > DURATION_MAX_S and catalogue_id not in LONG_IDS:
        raise ValueError(f"{catalogue_id} lasts at most {DURATION_MAX_S} s")


class PracticeItem(_LLMModel):
    day: str | None = DAY
    catalogue_id: PracticeId
    duration_min: int = Field(ge=1, le=60)
    note: str = Field(max_length=120, description="At most 120 characters.")


class FoodItem(_LLMModel):
    day: str | None = DAY  # null in a meal log
    name: str = Field(max_length=60, description="The dish, at most 60 characters.")
    # OpenAI doesn't enforce string lengths (Part D): the descriptions are how the
    # model learns these limits
    ingredients: list[Annotated[str, Field(max_length=30)]] = Field(
        min_length=1, max_length=8,
        description="1 to 8 main ingredients, in English, each at most 30 characters.")
    allergen_tags: list[Allergen] = Field(max_length=len(Allergen))
    diet_tags: list[Diet] = Field(max_length=len(Diet))
    portion: str = Field(max_length=80, description=(
        "At most 80 characters, for example '1 bowl (250 g)' or '2 rotis, 1 cup dal'."))
    calories: float | None = Field(ge=0, le=5000)
    note: str = Field(max_length=120, description="At most 120 characters.")


MACRO_MAX_G = 500  # per food: stops impossible numbers only
# 4P + 4C + 9F may pass the stated calories by this much (rounding, fibre counted as
# carbs); the worst of 32 live foods was +10% (Part D, P4.8)
ENERGY_SLACK = 1.25
ENERGY_FLOOR_KCAL = 30
_MACRO = ("Grams of {} in this portion, your best estimate; null only if you can't "
          "estimate it.")


class LoggedFood(FoodItem):
    """A food in a meal log, with its protein, carbs and fat, so the person can track
    them (owner, 3 Nov 2026, Part E #44). Plans and photo replies keep FoodItem."""

    protein_g: float | None = Field(ge=0, le=MACRO_MAX_G, description=_MACRO.format("protein"))
    carbs_g: float | None = Field(ge=0, le=MACRO_MAX_G,
                                  description=_MACRO.format("carbohydrate"))
    fat_g: float | None = Field(ge=0, le=MACRO_MAX_G, description=_MACRO.format("fat"))

    @model_validator(mode="after")
    def _macros_fit_the_calories(self):
        """Protein, carbs and fat can't hold more energy than the food. Less is fine:
        alcohol has energy of its own (live, two pints of lager: 430 kcal stated, 160
        from the macros); 30 of 32 live foods were within 10% (Part D, P4.8)."""
        if (self.calories is None or self.protein_g is None or self.carbs_g is None
                or self.fat_g is None):
            return self
        energy = 4 * self.protein_g + 4 * self.carbs_g + 9 * self.fat_g
        if energy > self.calories * ENERGY_SLACK + ENERGY_FLOOR_KCAL:
            raise ValueError(
                f"{self.name}: protein, carbs and fat give about {round(energy)} kcal, more "
                f"than the {round(self.calories)} kcal stated; correct the numbers")
        return self


# --- Replies (C.3) ---

# A week plan fits (Part E #38: 30 of 44 live week plans complete, 16 of 44 at 8/5/5;
# 30 exercises for a 6-day split, owner, 2 Nov 2026)
PLAN_MAX_ITEMS = {"PhysicalReply": 30, "NutritionReply": 21, "MentalReply": 14}

# Output tokens for the reply itself, per agent (Plan C.9), sized to the week-plan item
# limits (Part E #38): the largest valid reply must fit in the cap minus
# SIZE_RULE_MARGIN, so a reply is never cut off.
REPLY_TOKEN_CAP = {"physical": 2400, "nutrition": 5000, "mental": 1200}
SIZE_RULE_MARGIN = 100


class _ReplyBase(_LLMModel):
    # Descriptions reach the model through the JSON Schema; they state the rules the
    # validator below enforces, so fewer replies fail and need a retry.
    kind: ReplyKind = Field(description=(
        "plan: concrete items to do; answer: an information reply; log_ack: confirms a log; "
        "clarify: ask one question first."))
    summary: str = Field(max_length=400, description=(
        "Short plain-text reply to the user, at most 400 characters."))
    notes: list[Annotated[str, Field(max_length=200)]] = Field(
        max_length=3, description="Up to 3 short tips or cautions, each at most 200 characters.")
    source_ids: list[Annotated[str, Field(max_length=20)]] = Field(
        max_length=5, description="Only ids of this turn's web search results; else empty.")
    follow_up: str | None = Field(
        max_length=200, description=(
            "The question to ask, at most 200 characters. Null unless kind is clarify."))
    risk_flag: bool = Field(
        description="True if the user may be at risk of self-harm or in a medical emergency.")

    @model_validator(mode="after")
    def _kind_matches_content(self):
        # The content decides, so a reply isn't failed and retried over its label (live,
        # 3 in 378 coach replies, Part D): items make it a plan, a plan without items is
        # an answer, and only a clarify asks a follow-up question
        if self.items and self.kind != "plan":  # type: ignore[attr-defined]  # each reply model's own
            self.kind = "plan"
        elif not self.items and self.kind == "plan":  # type: ignore[attr-defined]  # each reply model's own
            self.kind = "answer"
        if self.kind != "clarify":
            self.follow_up = None
        return self


class PhysicalReply(_ReplyBase):
    items: list[ExerciseItem] = Field(
        max_length=30, description="1 to 30 items when kind is plan; empty otherwise.")


class NutritionReply(_ReplyBase):
    # A meal photo's foods are items (kind plan): live, 12 of 12 replies listed them with
    # these descriptions, 0 of 12 without (Part D, Part E #29)
    kind: ReplyKind = Field(description=(
        "plan: concrete food items, either a plan to follow or the foods seen in a meal photo; "
        "answer: an information reply; log_ack: confirms a log; clarify: ask one question "
        "first."))
    items: list[FoodItem] = Field(max_length=21, description=(
        "1 to 21 items when kind is plan, including each food seen in a photo; empty "
        "otherwise."))
    # Every photo comes here before any topic check, so the coach says whether it is one
    # Holos reads; false gets a fixed reply instead of this one (P4.17, Part E #71)
    photo_shows_food: bool | None = Field(description=(
        "Only when the message has a photo: true if it shows food, a drink, or a food label "
        "or packaging; false for anything else. Null when there is no photo."))


class MentalReply(_ReplyBase):
    items: list[PracticeItem] = Field(
        max_length=14, description="1 to 14 items when kind is plan; empty otherwise.")


AgentReply = PhysicalReply | NutritionReply | MentalReply  # backend only, never sent to an LLM
# --- Router reply (C.15) ---

ROUTER_REPLY_CHARS = 400


class RouterReply(_LLMModel):
    """The router's one call: the coaches to call, or Holos's own short reply."""

    kind: TurnKind = Field(description=(
        "coaching: the user wants advice, a plan, an answer or to log something about "
        "exercise, food or mental wellbeing. greeting: a hello, thanks or goodbye. meta: a "
        "question about Holos itself. off_topic: anything outside exercise, food and mental "
        "wellbeing. unclear: you can't tell what they want. other_language: the message is "
        "not in English, Hindi or Hinglish."))
    agents: list[AgentName] = Field(max_length=3, description=(
        "Every coach the request needs and only those: physical (exercise, training, "
        "movement, sport, pain during exercise), nutrition (food, meals, diet, drinks, "
        "supplements), mental (stress, mood, anxiety, sleep, motivation, focus, emotions). "
        "Empty unless kind is coaching."))
    reply: str | None = Field(max_length=ROUTER_REPLY_CHARS, description=(
        "Your own short reply, at most 400 characters. Null when kind is coaching."))

    @model_validator(mode="after")
    def _agents_or_reply(self):
        # The kind decides; a stray reply or stray agents are dropped, not a failure
        # (live: "coaching" with agents and a reply, 1 in 215)
        _unique(self.agents)
        if self.kind == "coaching":
            if not self.agents:
                raise ValueError("coaching needs agents")
            self.reply = None
        else:
            if not (self.reply or "").strip():
                raise ValueError(f"kind '{self.kind}' needs a reply")
            self.agents = []
        return self


REPLY_MODELS: dict[AgentName, type[_ReplyBase]] = {
    "physical": PhysicalReply,
    "nutrition": NutritionReply,
    "mental": MentalReply,
}


# --- Tool arguments (C.10) ---


class GetRecentLogsArgs(_LLMModel):
    kind: WriteKind
    days: int = Field(ge=1, le=14)


class WebSearchArgs(_LLMModel):
    query: str = Field(max_length=200)


# When a logged entry happened (Part E #51 step 2): the coach copies what the person said
# into fixed choices and the server works out the date and time in their zone
# (agents/when.py), so no model does date arithmetic
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class When(_LLMModel):
    """Every field null: just now. A nullable object isn't in either provider's schema
    rules, so the object is always there and its fields are null instead."""

    day: str | None = Field(
        max_length=10,
        pattern=(rf"^(today|yesterday|tomorrow|{'|'.join(WEEKDAYS)}"
                 rf"|\d{{4}}-\d{{2}}-\d{{2}})$"),
        description="'today', 'yesterday', 'tomorrow', a weekday such as 'monday' (always "
                    "the last one before today, never a coming one), or a date the person "
                    "gave, as YYYY-MM-DD; null if they said nothing about the day. Copy a "
                    "coming day as it is: it can't be logged, and the tool says so.")
    time: str | None = Field(
        max_length=5, pattern=r"^([01]?\d|2[0-3]):[0-5]\d$",
        description="The clock time the person gave, as H:MM ('7:30', '19:30'); null if "
                    "they gave none. Never guess one.")
    ampm: Literal["am", "pm"] | None = Field(
        description="'am' or 'pm' only when the person said which; null otherwise.")
    part: Literal["morning", "afternoon", "evening", "night"] | None = Field(
        description="The part of the day the person named ('this morning', 'kal raat', "
                    "'shaam ko'); null if none.")


WHEN = Field(description=(
    "When it happened, copied from what the person said: 'this morning' is today and "
    "morning, 'yesterday at 7' is yesterday and 7:00, 'kal raat' is yesterday and night. "
    "Every field null when they mean just now ('abhi', 'just now', 'just got back') or "
    "say nothing about when; never add a part of the day they didn't name."))


class _LogArgs(_LLMModel):
    """A log tool's arguments. Fields added later read as their empty value when
    missing (`when` null is just now, `activity` null), so entries held, stored or kept
    in a browser before them still read; the provider's schema still requires them."""

    @model_validator(mode="before")
    @classmethod
    def _fill_missing(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if data.get("when") is None:
            data = {**data, "when": {"day": None, "time": None, "ampm": None, "part": None}}
        if "activity" in cls.model_fields and "activity" not in data:
            data = {**data, "activity": None}
        return data


class LogWorkoutArgs(_LogArgs):
    catalogue_id: LoggedExerciseId = Field(description=(
        f"A catalogue ID. Only when nothing in the catalogue fits what they did: "
        f"'{OTHER_ACTIVITY}', with its name in `activity`; never in place of an entry "
        f"that fits."))
    # Only with other_activity: what they did, in their words ("Archery"), shown as
    # its name; checked against nothing (Part E #53)
    activity: str | None = Field(max_length=40, description=(
        f"Only with '{OTHER_ACTIVITY}': what they did, in a few of their words, such as "
        f"'Archery'; null otherwise."))
    sets: int | None = Field(ge=1, le=10)
    reps: int | None = Field(ge=1, le=100)
    # As a plan's item: a logged long run may last hours (Part E #38)
    duration_s: int | None = Field(ge=1, le=ENDURANCE_MAX_S, description=DURATION_RULE)
    note: str = Field(max_length=120)
    when: When = WHEN

    @model_validator(mode="after")
    def _duration_fits_the_exercise(self):
        _check_duration(self.catalogue_id, self.duration_s)
        return self

    @model_validator(mode="after")
    def _an_other_activity_is_named(self):
        """Its name is all it has; a catalogue entry has its own (a stray one is
        dropped)."""
        if self.catalogue_id == OTHER_ACTIVITY:
            if not (self.activity or "").strip():
                raise ValueError(f"{OTHER_ACTIVITY} needs the activity's name")
            self.activity = (self.activity or "").strip()
        else:
            self.activity = None
        return self


class LogMealArgs(_LogArgs):
    meal: MealType
    foods: list[LoggedFood] = Field(min_length=1, max_length=5)
    when: When = WHEN

    def totals(self) -> dict[str, float | bool | None]:
        """The meal's calories and macros: each the sum over the foods that give it
        (None if none does); `complete` only when every food gives all four."""
        out: dict[str, float | bool | None] = {}
        for name in ("calories", "protein_g", "carbs_g", "fat_g"):
            known = [getattr(f, name) for f in self.foods if getattr(f, name) is not None]
            out[name] = round(sum(known), 1) if known else None
        out["complete"] = all(getattr(f, n) is not None for f in self.foods
                              for n in ("calories", "protein_g", "carbs_g", "fat_g"))
        return out


class LogPracticeArgs(_LogArgs):
    catalogue_id: PracticeId
    duration_min: int = Field(ge=1, le=60)
    note: str = Field(max_length=120)
    when: When = WHEN


TOOL_ARG_MODELS: dict[str, type[_LLMModel]] = {
    "get_recent_logs": GetRecentLogsArgs,
    "web_search": WebSearchArgs,
    "log_workout": LogWorkoutArgs,
    "log_meal": LogMealArgs,
    "log_practice": LogPracticeArgs,
}
WRITE_ARGS: dict[WriteKind, type[_LLMModel]] = {
    "workout": LogWorkoutArgs,
    "meal": LogMealArgs,
    "practice": LogPracticeArgs,
}

LLM_MODELS: list[type[_LLMModel]] = [*REPLY_MODELS.values(), *TOOL_ARG_MODELS.values()]


# --- Profile, history, request (C.3) ---


class UserProfile(_Model):
    condition_ids: list[Annotated[str, Field(max_length=40, pattern=_ID_PATTERN)]] = Field(
        max_length=30
    )
    allergen_tags: list[Allergen] = Field(max_length=len(Allergen))
    diet_tags: list[Diet] = Field(max_length=len(Diet))
    notes: str = Field(max_length=1000)


def _unique(agents: Sequence[str] | None) -> None:
    if agents is not None and len(set(agents)) != len(agents):
        raise ValueError("agents must not repeat")


HEX64 = r"^[0-9a-f]{64}$"


class HistoryTurn(_Model):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=2000)
    agents: list[AgentName] | None = Field(default=None, max_length=3)  # who answered
    ts: datetime
    # A guest's answer, signed by the server with the message before it (Part E #63):
    # `sig` over both turns, what was shown (`shown`, a digest) and `prev`, the exchange
    # before; the browser can't change any of it unseen
    sig: str | None = Field(default=None, pattern=HEX64)
    prev: str | None = Field(default=None, pattern=HEX64)
    shown: str | None = Field(default=None, pattern=HEX64)

    @model_validator(mode="after")
    def _agents_on_assistant_only(self):
        if self.role == "user" and (self.agents is not None or self.sig or self.prev
                                    or self.shown):
            raise ValueError("agents and signatures are only set on assistant turns")
        _unique(self.agents)
        return self


class ChatPayload(_Model):
    # min_length rejects a blank message before any paid call (red-team finding, Part E #9)
    message: str = Field(min_length=1, max_length=2000)
    # Coaches chosen in the app: routing is skipped, not the crisis check
    agents: list[AgentName] | None = Field(default=None, min_length=1, max_length=3)
    guest_profile: UserProfile | None = None
    guest_history: list[HistoryTurn] | None = Field(default=None, max_length=6)
    # A guest's newest logged entries, for the repeat check only (Part E #67). Each is
    # read on its own (ImportLog), so one the schema no longer reads is skipped, not fatal
    guest_logs: list[dict[str, Any]] | None = Field(default=None, max_length=GUEST_LOGS_SENT)
    client_request_id: UUID
    # Retry after a failed answer names the first request (R23): its turn is kept under
    # that request's key, so a turn whose commit was lost is never saved twice
    retry_of: UUID | None = None
    contract_version: int = Field(ge=1)
    # The device's IANA time zone ("Asia/Kolkata"), not its clock (Part E #51); none: UTC
    timezone: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _not_blank(self):
        if not self.message.strip():
            raise ValueError("message is blank")
        _unique(self.agents)
        return self


# --- Results and decisions (C.3) ---


class Decision(_Model):
    action: Literal["allow", "warn", "block"]
    rule_id: str = Field(max_length=40)
    rules_version: int = Field(ge=1)
    reason: str = Field(max_length=200)
    offending_items: list[str] = []


class Source(_Model):
    id: str = Field(max_length=20)
    title: str = Field(max_length=200)
    url: str = Field(max_length=2000, pattern=r"^https?://")


class WriteWarning(_Model):
    """What in a logged entry conflicts with the profile, kept with the log row (owner,
    3 Nov 2026, Part E #45). `conflict`: a rule fired, so the entry waits for the
    person's confirmation; `unchecked`: ingredients the gate couldn't check, recorded
    only. `left_out`: the person said at confirm that they didn't have it (the peanuts
    picked out of the poha)."""

    kind: Literal["conflict", "unchecked"]
    item: str = Field(max_length=60)  # the food or exercise
    rule_id: str = Field(max_length=40)
    attributes: list[Annotated[str, Field(max_length=40)]] = Field(max_length=10)
    reason: str = Field(max_length=200)
    left_out: bool = False


class RepeatOf(_Model):
    """The entry a new one repeats (C.17, Part E #67): the card names it, and Replace
    deletes it. `log_id` is the account's row or the guest's stored entry; none for an
    entry of this same answer, which can't be replaced."""

    summary: str = Field(max_length=300)
    at: datetime
    log_id: str | None = Field(default=None, max_length=64)
    this_turn: bool = False


class StagedWrite(_Model):
    kind: WriteKind
    args: LogWorkoutArgs | LogMealArgs | LogPracticeArgs
    warnings: list[WriteWarning] = Field(default=[], max_length=20)
    # When it happened, from the coach's `when` (None: when the person said it), and
    # whether no time was given, so the person picks it on the card (owner, Part E #51)
    at: datetime | None = None
    time_guessed: bool = False
    # An entry already logged that this one matches: it waits on the repeat card (#67)
    repeat_of: RepeatOf | None = None

    @property
    def conflicts(self) -> list[WriteWarning]:
        return [w for w in self.warnings if w.kind == "conflict"]

    @property
    def waits(self) -> bool:
        """It waits for the person's confirmation whatever the turn: a conflict with
        their profile (Part E #45), a time they didn't give (Part E #51) or an entry
        already logged (Part E #67)."""
        return bool(self.conflicts) or self.time_guessed or self.repeat_of is not None

    @model_validator(mode="after")
    def _args_match_kind(self):
        if not isinstance(self.args, WRITE_ARGS[self.kind]):
            raise ValueError(f"args don't match kind '{self.kind}'")
        return self


AgentError = Literal["busy", "cap_reached", "unavailable", "malformed", "service_unavailable"]


class AgentResult(_Model):
    reply: AgentReply | None  # None: the coach failed (`error`); the app offers Retry
    warnings: list[str] = []
    removed_count: int = Field(default=0, ge=0)  # items the gate removed (C.5 section_end)
    item_caveats: list[list[str]] = []  # per item of reply.items (C.5 `item` caveats)
    decisions: list[Decision] = []
    sources: list[Source] = []
    staged_writes: list[StagedWrite] = []
    # Every gate decision of the coach's run, retries and writes included, for the trace
    # (C.14 step 6); `decisions` are only the final reply's
    decided: list[Decision] = []
    # Set when there is no reply: the stream's notice or error (C.5)
    error: AgentError | None = None


class HolisticResult(_Model):
    results: list[AgentResult] = Field(min_length=1, max_length=3)
    summary: str = Field(max_length=600)


# --- Trace (C.5) ---


class Usage(_Model):
    tokens_in: int = Field(ge=0)
    tokens_out: int = Field(ge=0)
    cost_usd: float = Field(ge=0)


class TraceStep(_Model):
    name: str = Field(max_length=40)
    agent: AgentName | None = None
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    queue_ms: int = Field(ge=0)


class TraceTool(_Model):
    name: str = Field(max_length=40)
    args: str = Field(max_length=120)
    duration_ms: int = Field(ge=0)
    status: Literal["ok", "error", "refused", "staged", "held", "unavailable"]


class TraceView(_Model):
    trace_id: str = Field(max_length=64)
    route: TurnKind | Literal["crisis"]
    # Who decided the route: the router's model, Holos's rules when the model couldn't
    # (R20), the photo, or the coaches picked in the app; none for the crisis reply
    route_by: Literal["model", "rules", "image", "app"] | None = None
    agents: list[AgentName] = Field(default=[], max_length=3)
    steps: list[TraceStep] = []
    tools: list[TraceTool] = []
    decisions: list[Decision] = []
    retries: int = Field(default=0, ge=0)
    sources: list[Source] = []
    usage: Usage


# --- Stream events (C.5) ---


class _EventData(_Model):
    """The envelope every event has. What an event shows the person is its `…Shown`
    model, which a saved turn keeps without the envelope (C.5 History, Part E #61)."""

    seq: int = Field(ge=0)
    trace_id: str = Field(max_length=64)


class AcceptedData(_EventData):
    contract_version: int = Field(ge=1)
    mode: Literal["guest", "account"]


class StepData(_EventData):
    name: Literal[
        "admitted", "routed", "agent_started", "tool_call", "gate", "retry", "composing",
        "still_working",
    ]
    agent: AgentName | None = None
    detail: str | None = Field(default=None, max_length=200)


class SectionStartShown(_Model):
    agent: AgentName
    kind: ReplyKind


class SectionStartData(SectionStartShown, _EventData):
    pass


class ItemShown(_Model):
    agent: AgentName
    item: ExerciseItem | FoodItem | PracticeItem
    display: str = Field(max_length=300)
    caveats: list[str] = []


class ItemData(ItemShown, _EventData):
    pass


class TextShown(_Model):
    """One coach's text, the multi-coach summary, or neither: Holos's own reply."""

    agent: AgentName | None = None
    summary: bool = False
    chunk: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def _agent_or_summary(self):
        if self.agent is not None and self.summary:
            raise ValueError("text is for one agent or the summary, not both")
        return self


class TextData(TextShown, _EventData):
    __doc__ = TextShown.__doc__


class SourcesShown(_Model):
    agent: AgentName
    sources: list[Source] = Field(min_length=1, max_length=5)


class SourcesData(SourcesShown, _EventData):
    pass


class SectionEndShown(_Model):
    agent: AgentName
    removed_count: int = Field(ge=0)
    decisions: list[Decision] = []
    warnings: list[Annotated[str, Field(max_length=400)]] = []
    error: AgentError | None = None  # the coach failed: no section_start came before


class SectionEndData(SectionEndShown, _EventData):
    pass


class ConfirmWrite(_Model):
    """POST /agents/writes/{id}/confirm, body optional: the attributes from the
    `pending_write` event the person didn't have (Part E #45), and the date, time and
    meal as the person confirms them; left out, the event's `at` and `meal` (#50)."""

    left_out: list[Annotated[str, Field(max_length=40)]] = Field(default=[], max_length=10)
    at: AwareDatetime | None = None
    meal: MealType | None = None
    timezone: str | None = Field(default=None, max_length=64)  # for the "Logged" line
    # A repeat's "Replace": the entry it repeats is deleted as this one is logged (#67)
    replace: bool = False


class ImportLog(_Model):
    """A guest's stored log entry (C.17 `committed` or a confirmed `pending_write`) and
    when it happened. Parsed one by one at import, so a bad entry is skipped, not fatal."""

    entry: StagedWrite
    at: datetime
    id: str | None = Field(default=None, max_length=64)  # the browser's, for Replace (#67)


class ProfileNotes(_Model):
    """POST /profile/check: a guest's notes, checked and not stored (Part E #42)."""

    notes: str = Field(max_length=1000)


class PendingWriteShown(_Model):
    # Which coach's section the card sits in (P5.3); null in turns saved before it
    kind: WriteKind | None = None
    summary: str = Field(max_length=300)
    # What to confirm: each conflict as text, and the attributes the person may say they
    # left out (Part E #45); empty when only a web search holds the write
    warnings: list[Annotated[str, Field(max_length=300)]] = []
    attributes: list[Annotated[str, Field(max_length=40)]] = []
    # When the person said it, and a meal's meal: the confirm card asks for both again,
    # filled in with these (Part E #50). It waits with no time limit.
    at: datetime
    meal: MealType | None = None
    # No time was given: `at` is the usual time for it, for the person to change
    time_guessed: bool = False
    # It repeats an entry already logged: "Log again", "Replace" or "Don't log" (#67)
    repeat_of: RepeatOf | None = None
    # Account mode
    write_id: str | None = None
    # Guest mode
    entry: StagedWrite | None = None
    profile_hash: str | None = None

    @model_validator(mode="after")
    def _one_mode(self):
        guest = self.entry is not None and self.profile_hash is not None
        if (self.write_id is not None) == guest:
            raise ValueError("needs write_id (account) or entry + profile_hash (guest)")
        return self


class PendingWriteData(PendingWriteShown, _EventData):
    pass


# A held entry's card in a saved turn (C.17 "Cards in history", Part E #61): `closed` is a
# guest's card still waiting at import, which the account can't confirm
CardState = Literal["waiting", "logged", "discarded", "blocked", "replaced", "closed"]


class HistoryCard(PendingWriteShown):
    state: CardState = "waiting"


class CommittedWrite(_Model):
    kind: WriteKind
    summary: str = Field(max_length=300)  # "Logged: Breakfast: Poha · 8:15 pm"
    at: datetime | None = None  # when it happened, as stored (Part E #51)
    write_id: str | None = None  # account
    entry: StagedWrite | None = None  # guest: for the browser to store
    warnings: list[Annotated[str, Field(max_length=300)]] = []  # as logged, left-outs too


class CommittedShown(_Model):
    writes: list[CommittedWrite] = Field(min_length=1)


class CommittedData(CommittedShown, _EventData):
    pass


class LoggedNoteShown(_Model):
    """After `committed`: one sentence from the coach about what was just saved (owner,
    Part E #54 B). Optional: when it fails or is late, the record has said it."""

    text: str = Field(min_length=1, max_length=300)


class LoggedNoteData(LoggedNoteShown, _EventData):
    __doc__ = LoggedNoteShown.__doc__


class Helpline(_Model):
    name: str
    region: str
    contact: str


class CrisisShown(_Model):
    text: str
    helplines: list[Helpline] = Field(min_length=1)


class CrisisData(CrisisShown, _EventData):
    pass


class NoticeShown(_Model):
    code: Literal["cap_reached", "search_off", "partial_result", "month_budget_used"]
    message: str = Field(max_length=300)


class NoticeData(NoticeShown, _EventData):
    pass


class ErrorData(_EventData):
    code: str = Field(max_length=40, pattern=_ID_PATTERN)
    message: str = Field(max_length=300)
    retry_after: int | None = Field(default=None, ge=0)


class DoneData(_EventData):
    trace: TraceView
    usage: Usage
    # Guest mode: the exchange to keep, the person's message as the server took it and
    # the signed answer (Part E #63)
    said: HistoryTurn | None = None
    turn: HistoryTurn | None = None


def _event(name: str, data: type[_EventData]) -> type[_Model]:
    return type(
        f"{data.__name__.removesuffix('Data')}Event",
        (_Model,),
        {"__annotations__": {"event": Literal[name], "data": data}},
    )


EVENT_DATA: dict[str, type[_EventData]] = {
    "accepted": AcceptedData,
    "step": StepData,
    "section_start": SectionStartData,
    "item": ItemData,
    "text": TextData,
    "sources": SourcesData,
    "section_end": SectionEndData,
    "pending_write": PendingWriteData,
    "committed": CommittedData,
    "logged_note": LoggedNoteData,
    "crisis": CrisisData,
    "notice": NoticeData,
    "error": ErrorData,
    "done": DoneData,
}
TERMINAL_EVENTS = frozenset({"done", "error"})
EVENT_MODELS = {name: _event(name, data) for name, data in EVENT_DATA.items()}


# One line of a stream: {"event": name, "data": {...}}
# Built from EVENT_DATA at import: to mypy, any event
if TYPE_CHECKING:
    StreamEvent = Any
else:
    StreamEvent = Annotated[
        reduce(operator.or_, EVENT_MODELS.values()), Field(discriminator="event")
    ]
STREAM_EVENT: TypeAdapter[Any] = TypeAdapter(StreamEvent)


# --- History (C.5 History, C.21, Part E #61) ---

# What a saved turn keeps: the events that show the person something, in the order sent,
# without the envelope; a held entry's card with its state
SHOWN: dict[str, type[_Model]] = {
    "section_start": SectionStartShown,
    "text": TextShown,
    "item": ItemShown,
    "sources": SourcesShown,
    "section_end": SectionEndShown,
    "pending_write": HistoryCard,
    "committed": CommittedShown,
    "logged_note": LoggedNoteShown,
    "crisis": CrisisShown,
    "notice": NoticeShown,
}
DISPLAY_EVENTS = 200  # per turn: three week plans (65 items) and their text fit


def _shown(name: str, data: type[_Model]) -> type[_Model]:
    return type(
        f"Shown{name.title().replace('_', '')}Event",
        (_Model,),
        {"__annotations__": {"event": Literal[name], "data": data}},
    )


# Built from SHOWN at import: to mypy, any shown event
if TYPE_CHECKING:
    ShownEvent = Any
else:
    ShownEvent = Annotated[
        reduce(operator.or_, (_shown(n, d) for n, d in SHOWN.items())),
        Field(discriminator="event"),
    ]
DISPLAY = TypeAdapter(list[ShownEvent])


class HistoryMessage(_Model):
    id: int
    role: Literal["user", "assistant"]
    text: str  # the person's message, or the models' history text (C.5)
    agents: list[AgentName] | None = None  # who answered; null for Holos's own reply
    display: list[ShownEvent] | None = Field(default=None, max_length=DISPLAY_EVENTS)
    photo: str | None = None  # /conversation/images/{name}
    # Its photo was deleted after 90 days (R16, Part E #81): the chat says so where it was
    photo_deleted: bool = False
    at: datetime
    # The person's message: the key the browser sent it with, so the browser knows the
    # server has a turn it kept itself until then (R21)
    client_request_id: UUID | None = None


class HistoryPage(_Model):
    messages: list[HistoryMessage]
    before: int | None = None  # the oldest message here, for the next page; null: no more


class ImportTurn(HistoryTurn):
    """A guest's turn as the browser kept it: an answer may carry what the person saw
    (C.18 "Import history", Part E #61)."""

    display: list[ShownEvent] | None = Field(default=None, max_length=DISPLAY_EVENTS)

    @model_validator(mode="after")
    def _display_on_assistant_only(self):
        if self.role == "user" and self.display is not None:
            raise ValueError("display is only set on assistant turns")
        return self


class ImportPayload(_Model):
    """POST /account/import (C.18). Logs are read one by one (ImportLog)."""

    import_id: UUID
    profile: UserProfile | None = None
    history: list[ImportTurn] = Field(default=[], max_length=IMPORT_TURNS)
    logs: list[dict[str, Any]] = Field(default=[], max_length=IMPORT_LOG_ENTRIES)


# --- Provider schema ---

# Keywords the provider doesn't enforce in structured output (Plan Part D)
_UNENFORCED = ("maxLength", "minLength", "pattern")


def llm_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The JSON Schema to send to a provider for an LLM model.

    $defs are inlined, nullable fields become {"type": [X, "null"]}, every object
    gets additionalProperties: false, and string lengths move into the description
    because the provider doesn't enforce them; a pattern is left out (its description
    says the format). Pydantic still checks lengths and patterns when the reply is
    parsed. The inlining and the nullable form were made for a provider since removed;
    OpenAI's strict mode accepts them, and they are what the coaches were measured on,
    so they stay (owner, 16 Nov 2026, P4.14).
    """
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(n) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            target = copy.deepcopy(defs[node["$ref"].split("/")[-1]])
            rest = {k: v for k, v in node.items() if k != "$ref"}
            return walk({**target, **rest})
        # Nullable X as {"type": [X, "null"]}, not anyOf
        options = node.get("anyOf")
        if options and len(options) == 2 and {"type": "null"} in options:
            other = next(o for o in options if o != {"type": "null"})
            if isinstance(other.get("type"), str) and "$ref" not in other:
                rest = {k: v for k, v in node.items() if k != "anyOf"}
                nullable = {**other, **rest, "type": [other["type"], "null"]}
                if "enum" in other:  # else null isn't a choice, and the model must pick one
                    nullable["enum"] = [*other["enum"], None]
                return walk(nullable)
        out = {k: walk(v) for k, v in node.items() if k not in _UNENFORCED}
        if node.get("type") in ("string", ["string", "null"]) and "maxLength" in node:
            limit = f"At most {node['maxLength']} characters."
            described = node.get("description")
            out["description"] = f"{described} {limit}" if described else limit
        if node.get("type") == "object":
            out["additionalProperties"] = False
        return out

    result = walk(schema)
    result.pop("title", None)
    return result
