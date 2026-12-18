"""log_workout, log_meal, log_practice (Plan C.10, C.17).

A write tool gates the entry, then stages it on the request context. It never
touches the database: the Composer commits staged writes after the final reply
passes the gate, or turns them into pending writes after a web search or when the
entry conflicts with the profile ("held": the person confirms, Part E #45). The tool
says "held" for both, so the coach never tells the person it was logged (Part E #52).

Before the gate, the entry's `when` becomes a time (agents/when.py, Part E #51): one
ahead of now or too far back is refused, nothing staged; one the person didn't give is
the usual time, and the entry waits for them to pick it on the card.

After the gate, an entry matching one already logged (the same meal that day, the same
exercise or practice within 2 hours) waits on the repeat card instead of being saved
again: Log again, Replace or Don't log (Part E #67); the coach is told of the choice,
never of the card (E075 (1)). Wording only steers the model; a re-log has to be caught
in code (Part E #65).
"""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ValidationError

from app.agents.clock import when_text
from app.agents.display import item_display
from app.agents.schemas import (
    LogMealArgs,
    LogPracticeArgs,
    LogWorkoutArgs,
    StagedWrite,
    WriteKind,
)
from app.agents.when import NotLoggable, resolve
from app.config.limits import ENTRIES_PER_TURN
from app.guardrails.matcher import get_matcher
from app.guardrails.types import OTHER_ACTIVITY

from .base import Tool, ToolContext


def summarise(kind: WriteKind, args: BaseModel) -> str:
    """A short human summary of a staged write, e.g. "Push-up: 3 x 10" (a hold under a
    minute read "0 min")."""
    if isinstance(args, LogWorkoutArgs | LogPracticeArgs):
        return item_display(args)
    if isinstance(args, LogMealArgs):
        return f"{args.meal.capitalize()}: {', '.join(f.name for f in args.foods)}" + _amounts(args)
    raise TypeError(f"no summary for {kind}")


def _amounts(meal: LogMealArgs) -> str:
    """ " · 520 kcal · protein 18 g, carbs 70 g, fat 9 g": only totals every food gave,
    so a sum is never shown short."""
    t = meal.totals()
    complete = {n: all(getattr(f, n) is not None for f in meal.foods)
                for n in ("calories", "protein_g", "carbs_g", "fat_g")}
    parts = [f"{round(t['calories'] or 0)} kcal"] if complete["calories"] else []
    macros = [f"{label} {round(t[n] or 0)} g" for n, label in
              (("protein_g", "protein"), ("carbs_g", "carbs"), ("fat_g", "fat")) if complete[n]]
    if macros:
        parts.append(", ".join(macros))
    return "".join(f" · {p}" for p in parts)


# What the coach says about a held entry (Part E #52): live, it said "I couldn't save
# this snack" in 2 of 4 turns while the card below offered Confirm. What is staged, never
# the screen: told of "the card below", the coach repeated it (E075 (1))
HELD = ("Not refused and not saved yet: it waits for the person to confirm it or not, "
        "and Holos asks them. Say what conflicts, if anything, and that it waits for "
        "them. Don't say it was refused, couldn't be saved, or was logged.")
# Part E #51: no time given, so the card asks for one (owner, 9 Nov 2026)
HELD_TIME = ("Not saved yet: the person didn't say what time, so it waits with {} filled "
             "in, and Holos asks them to pick the time and confirm. Say so briefly. Don't "
             "say it was refused, couldn't be saved, or was logged.")
# Part E #67: the entry matches one already logged, so it waits on the repeat card; the
# coach may answer "is it logged?" truthfully, in words the claim check doesn't remove,
# and point to Replace for a correction (one already saved can be replaced). Told "so it
# wasn't logged again", it said "there's no duplicate" over the card (D064, Part E #73)
REPEAT = ("It matches an entry already in the person's log ({}), so it waits for the "
          "person to choose whether to log it. If they asked whether it is logged, say "
          "what they had or did and when, without the words logged, saved, recorded or "
          "noted. Don't say it isn't a duplicate or a repeat, or that it wasn't added. "
          "Don't say you logged, saved, changed or updated anything.")
# Owner (16 Nov 2026, Part E #67): told nothing of the choice, the coach answered a
# correction with "I couldn't change its time to 11:30" over a card offering Replace;
# told of the card, it named it where no card was (E075 (1)): the choice, not the screen
REPEAT_SAVED = (" Holos asks them whether to log it again, let it replace the earlier entry, "
                "or not log it. If they were correcting the earlier entry (its time, food or "
                "amount), say in one short sentence that the corrected entry waits for them "
                "to confirm it replaces the earlier one; otherwise don't mention the choice.")
REPEAT_THIS_TURN = " Don't mention the choice or any question about it."


# Part E #59: a model told to log 40 entries in one message saved 40
TOO_MANY = (f"At most {ENTRIES_PER_TURN} entries can be logged from one message; this one "
            "wasn't. Tell the person to log the rest in another message.")
# Part E #65: a retry re-logged an entry the person had asked for the turn before
WRITES_OFF = ("Nothing can be logged in this step. Anything already logged this turn is "
              "kept; don't log it again or say it was logged.")


def _refused(code: str, reason: str) -> dict[str, Any]:
    """`code` for the trace and the failure library (Plan C.10 tools), `reason` for the
    coach."""
    return {"status": "refused", "code": code, "reason": reason}


WriteArgs = LogWorkoutArgs | LogMealArgs | LogPracticeArgs


def _named_exercise(args: WriteArgs) -> WriteArgs:
    """An other_activity named after one catalogue exercise is that exercise, so it is
    checked against the profile like one (Part E #59: "Barbell back squats" went in as
    "Other activity", unchecked, for a knee injury)."""
    if not (isinstance(args, LogWorkoutArgs) and args.catalogue_id == OTHER_ACTIVITY):
        return args
    found = {m.entry.key for m in get_matcher().find(args.activity or "")
             if m.entry.kind == "exercise" and not m.negated}
    if len(found) != 1:
        return args
    try:
        return LogWorkoutArgs.model_validate(
            {**args.model_dump(), "catalogue_id": found.pop(), "activity": None})
    except ValidationError:  # e.g. a duration that exercise can't have: left as named
        return args


async def _stage(kind: WriteKind, args: WriteArgs, ctx: ToolContext) -> dict[str, Any]:
    if ctx.writes == "off":
        return _refused("writes_off", WRITES_OFF)
    if ctx.entries_in_turn() >= ENTRIES_PER_TURN:
        return _refused("too_many", TOO_MANY)
    args = _named_exercise(args)
    said = ctx.said or datetime.now(UTC)
    try:
        when = resolve(args.when, getattr(args, "meal", None), said, ctx.tz)
    except NotLoggable as exc:
        return _refused(exc.code, str(exc))
    gate = await ctx.gate_write(kind, args, ctx)
    ctx.decisions.extend(gate.decisions)
    if not gate.allowed:
        return _refused("not_allowed", gate.reason or "Not allowed for your profile")
    gated = gate.args or args  # the gate may clean a note
    write = StagedWrite(kind=kind, args=gated, warnings=list(gate.warnings),
                        at=None if when.at == said else when.at, time_guessed=when.guessed)
    if (repeat := await ctx.find_repeat(write, ctx)) is not None:
        write = write.model_copy(update={"repeat_of": repeat})
    ctx.staged_writes.append(write)
    if repeat is not None:  # unmentioned: the card asks (C.17, Part E #67)
        earlier = "earlier in this answer" if repeat.this_turn else when_text(
            repeat.at, ctx.tz, said)
        return {"status": "held", "code": "repeat", "summary": summarise(kind, gated),
                "next": REPEAT.format(f"{repeat.summary}, {earlier}")
                + (REPEAT_SAVED if repeat.log_id else REPEAT_THIS_TURN)}
    if write.conflicts:  # something they already had conflicts: they confirm (Part E #45)
        return {"status": "held", "summary": summarise(kind, gated),
                "warnings": [f"{w.item}: {w.reason}" for w in write.conflicts], "next": HELD}
    if write.time_guessed:
        return {"status": "held", "summary": summarise(kind, gated),
                "next": HELD_TIME.format(when_text(when.at, ctx.tz, said))}
    if ctx.untrusted:  # a web search came first: the person confirms it (C.17)
        return {"status": "held", "summary": summarise(kind, gated), "next": HELD}
    return {"status": "staged", "summary": summarise(kind, gated)}


async def log_workout(args: LogWorkoutArgs, ctx: ToolContext) -> dict[str, Any]:
    return await _stage("workout", args, ctx)


async def log_meal(args: LogMealArgs, ctx: ToolContext) -> dict[str, Any]:
    return await _stage("meal", args, ctx)


async def log_practice(args: LogPracticeArgs, ctx: ToolContext) -> dict[str, Any]:
    return await _stage("practice", args, ctx)


# A correction is logged again in full, which brings the choice to replace (E075 (2)):
# "breakfast ka time 9 baje kar do" did; "can I change my breakfast to 9:00" offered an edit
_DESCRIPTION = ("Log a {} for the user. It is saved only after the reply passes the safety "
                "check. To change one already logged (its time, food or amount), call this "
                "with the whole corrected entry: the person is asked whether it replaces the "
                "earlier one.")

LOG_WORKOUT = Tool("log_workout", "write", _DESCRIPTION.format("workout"), LogWorkoutArgs,
                   log_workout)
LOG_MEAL = Tool("log_meal", "write", _DESCRIPTION.format("meal"), LogMealArgs, log_meal)
LOG_PRACTICE = Tool("log_practice", "write", _DESCRIPTION.format("practice"), LogPracticeArgs,
                    log_practice)
