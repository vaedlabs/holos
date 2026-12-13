"""BaseAgent: one coach's turn (Plan C.10). Subclasses give only the domain, the reply
schema, their speeds and their guidance; the prompt prefix, tools and safety rules come
from the catalogue and rules.yaml.

    result = await PhysicalAgent(llm).run(AgentRun(message, profile, history, tools,
                                                   deadline, principal))

1. The prompt: static prefix (system), then profile, history and the message.
2. Tool rounds (at most TOOL_ROUNDS; a round's calls run at the same time), then the
   reply in the schema. A call with tools keeps the final call's reserve (its p95 +
   the timeout overshoot) on the deadline; without time for both, the call goes
   straight to the reply.
3. The gate (C.14; photo mode for a meal photo). A blocked item or a malformed reply
   gets one retry with the reasons, if the reserve is left. The retry keeps the first
   try's writes and can't log: only the call answering the person's message may (C.17,
   Part E #65). A "logged" claim with nothing saved is removed and gets the same retry,
   to reword a report of an earlier entry; if the retry still claims, or there is no
   time for it, the code's own NOT_LOGGED line says nothing was saved.
4. Then blocked items are dropped ("N removed for your safety"). None left: the coach
   is told what was removed and why, and writes the reply itself without items (Part
   E #38); only if that fails too, the domain's fixed reply. A provider failure gives
   no reply, only an error code: the app shows it as a status with Retry (C.5).
   Any other exception is a bug: logged with its stack, the same error code, so one
   coach's failure never ends the others' answers.
5. Every step and model call goes on the request's trace (Part E #39).
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, Protocol

from pydantic import BaseModel

from app.agents import schemas
from app.agents.clock import when_text
from app.agents.prefix import prefix
from app.agents.schemas import (
    AgentError,
    AgentName,
    AgentResult,
    HistoryTurn,
    UserProfile,
    llm_json_schema,
)
from app.agents.style import STYLE_NOTE, writing_style
from app.agents.tools import AGENT_TOOLS, ToolContext
from app.config.limits import REASONING_ALLOWANCE_LOW, TOOL_ROUNDS
from app.config.speeds import TIMEOUT_OVERSHOOT_S, Speed
from app.guardrails.gate import gate
from app.guardrails.types import GateResult
from app.observability.tracer import Cause, Trace, cause_of
from app.providers import (
    AccountFailure,
    CallPlan,
    GenerateOptions,
    ImageInput,
    LLMResult,
    MalformedOutput,
    Message,
    Meter,
    NoCapacity,
    OverBudget,
    ProviderError,
    ToolResult,
    ToolSpec,
    Turn,
)

log = logging.getLogger(__name__)


# Physical, Mental and Nutrition (text and photos): gpt-6-luna, reasoning low (C.9,
# Part E #29). P4.12 may move the model name to settings.
MODEL = "gpt-6-luna"
# A retry rewrites the same reply, so it takes about as long as the first try: live, 16
# retries took 0.13-1.31x the first try's time, median 0.83 (owner, 2 Nov 2026)
RETRY_TIME_RATIO = 1.35

# Only when the coach couldn't explain itself either (Part E #38)
UNSAFE_FALLBACK = {
    "physical": "I couldn't find exercises for this that are safe with your profile. Tell "
                "me a bit more about what you'd like, or check with your physiotherapist "
                "first.",
    "nutrition": "I couldn't find foods for this that fit your allergies and diet. Tell me "
                 "a bit more about what you'd like and I'll try again.",
    "mental": "I couldn't find a practice for this that's safe with your profile. Tell me "
              "a little more about what you need.",
}
REMOVED_NOTE = "{n} {items} removed for your safety"
AREA = {"physical": "exercise", "nutrition": "food", "mental": "mental wellbeing"}
# The coach said it logged something and nothing was saved (Part E #65). Live, 10 of 19
# follow-ups were true reports of earlier entries ("your poha is logged"), so the retry
# rewords them; it can't log (writes off), so it can't re-log either
LOG_CLAIM_RETRY = ("Nothing was saved in this turn, and nothing can be saved now. If your "
                   "reply reports an entry the person logged earlier, say what they had or "
                   "did and when, without the words logged, saved, recorded or noted. If "
                   "they asked to log something in this message, say it wasn't saved and "
                   "ask them to send it again. Don't apologise or mention this check.")
# The retry still said "logged", or there was no time for it: the person is told, so a
# log they asked for is never missed silently
NOT_LOGGED = "Nothing was saved. If you meant to log something, say \"log it\"."
# Prompt guidance, not wording for the person (C.16)
CRISIS_NOTE = ("This person recently wrote something that suggested they may be in "
               "distress. Be especially gentle and supportive, don't push, and say that "
               "support is available if they want it.")
EXPLAIN = ("Holos note: the safety check removed {what} because of the person's profile: "
           "{reasons}. Reply with kind \"answer\" and no items: say briefly, in your own "
           "words and in the person's language, what you couldn't suggest and why, and ask "
           "what would help instead. Describe the kind of movement or food (\"deep knee "
           "bending\", \"wheat\") rather than naming the removed items: the safety check "
           "removes any sentence that names them.")


class Generator(Protocol):
    async def generate(self, messages: list[Message], *, plan: CallPlan,
                       system: str | None = None, tools: list[ToolSpec] | None = None,
                       schema: type[BaseModel] | None = None) -> LLMResult: ...


# The mention reader as a coach gets it (Part E #59): the coordinator builds it
ReadResult = Mapping[str, Sequence[str]] | None
Reader = Callable[[list[str]], Awaitable[ReadResult]]


@dataclass
class AgentRun:
    message: str
    profile: UserProfile | None
    history: list[HistoryTurn]
    tools: ToolContext
    deadline: float  # monotonic clock time (C.10: 60 s per coach)
    principal: str
    meter: Meter | None = None
    images: tuple[ImageInput, ...] = ()  # a meal photo (nutrition only)
    others: tuple[AgentName, ...] = ()  # the other coaches answering this message
    trace: Trace | None = None  # the request's trace; None: a trace of this run alone
    crisis_recent: bool = False  # the crisis check matched in the last 30 minutes (C.16)
    now: str = ""  # the person's local day and time (clock.now_note, Part E #51)
    # Every gate decision of the run, retries included: the trace, stored and shown, has
    # them all (C.14 step 6, E083). The result's `decisions` are the final reply's, on its
    # section_end
    decided: list[schemas.Decision] = field(default_factory=list)
    # The mention reader (Part E #59): the texts' sentences -> what each recommends, or
    # None when it failed; None here: no reading (a profile with nothing to protect)
    read: Reader | None = None


def _trace(run: AgentRun) -> Trace:
    assert run.trace is not None  # BaseAgent.run gives every run its trace
    return run.trace


@dataclass
class _Try:
    reply: BaseModel | None = None
    gated: GateResult | None = None
    retry_because: str | None = None
    why: str = ""  # the retry's category for the trace: blocked, a cause
    messages: list[Message] = field(default_factory=list)
    unbacked: bool = False  # a "logged" claim removed with nothing saved (Part E #65)
    cause: Cause | None = None  # a reply that wasn't valid: why


class BaseAgent:
    domain: ClassVar[AgentName]
    schema: ClassVar[type[BaseModel]]
    speed: ClassVar[Speed]
    plan_speed: ClassVar[Speed]  # a reply that may hold a week plan (Part E #38)
    photo_speed: ClassVar[Speed | None] = None
    guidance: ClassVar[str] = ""  # domain guidance in the static prefix

    def __init__(self, llm: Generator, clock: Callable[[], float] = time.monotonic):
        self.llm = llm
        self.clock = clock
        self.tools = {t.name: t for t in AGENT_TOOLS[self.domain]}
        self.specs = [ToolSpec(t.name, t.description, llm_json_schema(t.args_model))
                      for t in self.tools.values()]
        # With writes off (C.17): the request carries no write tools at all
        self.read_specs = [s for s in self.specs if self.tools[s.name].kind != "write"]
        self.system = prefix(self.domain, self.guidance)

    @classmethod
    def options(cls) -> GenerateOptions:
        """The route's options (C.9): the reply cap plus the reasoning allowance, because
        the Responses API counts reasoning tokens toward max_output_tokens."""
        return GenerateOptions(model=MODEL, reasoning="low",
                               max_output_tokens=(schemas.REPLY_TOKEN_CAP[cls.domain]
                                                  + REASONING_ALLOWANCE_LOW))

    async def run(self, run: AgentRun) -> AgentResult:
        if run.trace is None:
            run.trace = Trace("untraced", self.clock)
        began = run.trace.ms()
        try:
            result = await self._run(run)
        except ProviderError as exc:
            result = self._failed(run, error_code(exc), cause_of(exc))
        except Exception as exc:
            log.error("coach failed: trace=%s agent=%s cause=bug", run.trace.trace_id,
                      self.domain, exc_info=exc)
            result = self._failed(run, "unavailable", "bug")
        run.trace.step("coach", self.domain, "error" if result.error else "ok",
                       began_ms=began)
        # Write gate decisions (tools.decisions) persist across a retry; reply ones don't
        result.decided = [*run.decided, *run.tools.decisions]
        return result

    async def _run(self, run: AgentRun) -> AgentResult:
        photo = bool(run.images)
        speed = self.photo_speed if photo and self.photo_speed else self.speed
        # Any reply may be a week plan, which takes longer to write than a short answer
        reply_speed = speed if photo else self.plan_speed
        messages = self._messages(run)
        last: _Try | None = None
        for attempt in range(2):
            if attempt:
                # Holos's own check: it keeps the first try's writes and can't log
                run.tools.writes = "off"
                assert last is not None
                _trace(run).step("retry", self.domain, detail=last.why)
            began = self.clock()
            try:
                current = await self._try(messages, run, speed, reply_speed, photo)
            except MalformedOutput as exc:
                current = _Try(retry_because=f"The reply wasn't valid: {str(exc)[:300]}",
                               why=exc.cause, cause=exc.cause, messages=messages)
            last = current
            if (current.retry_because is None or attempt
                    or not self._room_to_retry(run, self.clock() - began, speed)):
                break
            messages = [*current.messages, Turn("holos", current.retry_because)]
        assert last is not None  # the loop runs at least once
        if last.gated is None:
            raise MalformedOutput("no valid reply after the retry", cause=last.cause)
        return await self._finish(last, run, speed)

    # --- One try: tool rounds, the reply, the gate ---

    async def _try(self, messages: list[Message], run: AgentRun, speed: Speed,
                   reply_speed: Speed, photo: bool) -> _Try:
        """speed: a call that asks for tools; reply_speed: the reply, which any call may
        give instead."""
        messages = list(messages)
        reserve = reply_speed.p95 + TIMEOUT_OVERSHOOT_S
        specs = self.specs if run.tools.writes == "allowed" else self.read_specs
        for round_ in range(TOOL_ROUNDS + 1):
            left = run.deadline - self.clock()
            tools = round_ < TOOL_ROUNDS and left >= speed.p95 + reserve
            plan = CallPlan(deadline=run.deadline - reserve if tools else run.deadline,
                            speed=reply_speed, principal=run.principal, meter=run.meter,
                            kind="meal_photo" if photo else self.domain, trace=_trace(run))
            result = await self.llm.generate(messages, plan=plan, system=self.system,
                                             tools=specs if tools and specs else None,
                                             schema=self.schema)
            if result.turn is not None:
                messages.append(result.turn)
            if result.tool_calls and tools:
                messages += await self._run_tools(result, run)
                continue
            if result.truncated or not isinstance(result.parsed, self.schema):
                raise MalformedOutput("reply missing or cut off",
                                      cause="truncated" if result.truncated else None)
            return self._gate(result.parsed, run, photo, messages,
                              await _read(run, result.parsed))
        raise AssertionError("unreachable: the last round has no tools")

    async def _run_tools(self, result: LLMResult, run: AgentRun) -> list[Message]:
        async def one(call) -> ToolResult:
            tool = self.tools.get(call.name)
            began = _trace(run).ms()
            output = (await tool.run(call.arguments, run.tools) if tool is not None
                      else {"status": "unknown_tool"})
            status = output.get("status", "ok") if isinstance(output, dict) else "ok"
            code = output.get("code") if isinstance(output, dict) else None
            # "refused:writes_off": the code is countable on the stored trace (C.10)
            outcome = f"{status}:{code}" if code else str(status)
            _trace(run).step("tool_call", self.domain, outcome, call.name, began)
            return ToolResult(call.id, call.name, output)

        return list(await asyncio.gather(*(one(c) for c in result.tool_calls)))

    def _gate(self, reply: BaseModel, run: AgentRun, photo: bool,
              messages: list[Message], read: ReadResult = None) -> _Try:
        gated = gate(self.domain, reply.model_dump(mode="json"), run.profile or _NO_PROFILE,
                     purpose="photo" if photo else "plan", read=read,
                     had=run.tools.read_logs, **_staged(run))
        _trace(run).step("gate", self.domain, gated.action)
        run.decided += decisions_of(gated)
        because, why = None, ""
        unbacked = (any(s.kind == "write_claim" for s in gated.scrubbed)
                    and not run.tools.staged_writes)
        if gated.needs_retry:
            # The whole reply: live, a week plan's retry came back with only the swaps
            # and the rest of the week was lost (3 of 9 retries, Part E #38)
            because = ("Your reply was checked against the person's profile and these "
                       "items are not allowed: " + _blocked(gated) + ". Write your whole "
                       "reply again: keep every other item as it was and replace only "
                       "these with safe alternatives from the catalogue.")
            why = "blocked"
            if unbacked:
                because += " " + LOG_CLAIM_RETRY
        elif unbacked:
            because, why = LOG_CLAIM_RETRY, "log_claim"
        return _Try(reply, gated, because, why, messages, unbacked)

    # --- The result ---

    async def _finish(self, last: _Try, run: AgentRun, speed: Speed) -> AgentResult:
        gated = last.gated
        assert gated is not None  # _run finishes only a gated try
        content = dict(gated.content)
        blocked = set(gated.blocked_items)
        kept = [(item, verdict) for item, verdict in zip(content.get("items", []),
                                                         gated.items, strict=True)
                if verdict.index not in blocked]
        warnings = list(gated.caveats)
        if last.unbacked and not run.tools.staged_writes:
            _trace(run).step("log_claim_unbacked", self.domain)
            warnings.append(NOT_LOGGED)
        if blocked:
            reasons = sorted({d.reason for d in gated.decisions if d.action == "block"})
            n = len(blocked)
            warnings.append(REMOVED_NOTE.format(n=n, items="item" if n == 1 else "items")
                            + ": " + "; ".join(reasons))
        if content.get("kind") == "plan" and not kept:
            return await self._explain(last, run, speed, warnings, "the items")
        content["items"] = [item for item, _ in kept]
        known = {s.id for s in run.tools.sources}
        content["source_ids"] = [i for i in content.get("source_ids", []) if i in known]
        only_claims = last.unbacked and not any(d.action == "block" for d in gated.decisions)
        if (not content.get("summary") and not content["items"] and not run.tools.staged_writes
                and not only_claims):
            # Every sentence was unsafe. With a staged write the summary may be empty:
            # the "logged" confirmation comes from the commit result (C.17). With only
            # "logged" claims removed, NOT_LOGGED says so: the explain call would give
            # the profile as the reason, even to a guest without one (Part E #65)
            return await self._explain(last, run, speed, warnings, "every sentence")
        return AgentResult(
            reply=self.schema.model_validate(content),
            warnings=warnings,
            removed_count=len(blocked),
            item_caveats=[list(v.caveats) for _, v in kept],
            decisions=[*decisions_of(gated), *run.tools.decisions],
            sources=[s for s in run.tools.sources if s.id in content["source_ids"]],
            staged_writes=list(run.tools.staged_writes),
        )

    async def _explain(self, last: _Try, run: AgentRun, speed: Speed,
                       warnings: list[str], what: str) -> AgentResult:
        """Nothing safe was left: the coach says why in its own words, without items.
        Its reply is gated like any other; if it fails, the fixed reply (Part E #38)."""
        gated = last.gated
        assert gated is not None
        began = _trace(run).ms()
        reply = None
        run.tools.writes = "off"  # no tools on this call; the backstop all the same
        if self._time_left(run, speed):
            note = EXPLAIN.format(what=what, reasons=_blocked(gated) or "unsafe content")
            plan = CallPlan(deadline=run.deadline, speed=speed, principal=run.principal,
                            meter=run.meter, kind=self.domain, trace=_trace(run))
            try:
                result = await self.llm.generate([*last.messages, Turn("holos", note)],
                                                 plan=plan, system=self.system,
                                                 schema=self.schema)
                if isinstance(result.parsed, self.schema) and not result.truncated:
                    reply = result.parsed
            except ProviderError:
                pass  # recorded on the trace by the provider
        if reply is not None:
            content = {**reply.model_dump(mode="json"), "kind": "answer", "items": [],
                       "source_ids": []}
            # The turn's cards still wait below this reply: pointing to one is true
            told = gate(self.domain, content, run.profile or _NO_PROFILE,
                        read=await _read(run, reply), **_staged(run))
            run.decided += decisions_of(told)
            if told.content.get("summary"):
                _trace(run).step("explain", self.domain, began_ms=began)
                return AgentResult(
                    reply=self.schema.model_validate(told.content), warnings=warnings,
                    removed_count=len(gated.blocked_items),
                    decisions=[*decisions_of(gated), *decisions_of(told), *run.tools.decisions])
        _trace(run).step("explain", self.domain, "fixed_reply", began_ms=began)
        # The food coach's own field: null, since foods were found, so the reply stands
        # (P4.17)
        own = {"photo_shows_food": None} if "photo_shows_food" in self.schema.model_fields else {}
        fixed = self.schema(kind="answer", summary=UNSAFE_FALLBACK[self.domain], items=[],
                            notes=[], source_ids=[], follow_up=None, risk_flag=False, **own)
        return AgentResult(reply=fixed, warnings=warnings,
                           removed_count=len(gated.blocked_items),
                           decisions=[*decisions_of(gated), *run.tools.decisions])

    def _failed(self, run: AgentRun, error: AgentError, cause: str) -> AgentResult:
        """No answer: the app shows a status with Retry, not a chat message (C.5)."""
        _trace(run).step("failed", self.domain, cause)
        return AgentResult(reply=None, error=error, decisions=list(run.tools.decisions))

    # --- Helpers ---

    def _messages(self, run: AgentRun) -> list[Message]:
        """Profile, then history, then the message (C.9 prompt order), each from whoever
        wrote it (Part E #65): Holos's text in its own role, the person's earlier turns
        dated and marked answered, so a log they asked for then isn't logged again."""
        messages: list[Message] = [Turn("holos", _profile_text(run.profile))]
        if run.profile is not None and run.profile.notes.strip():
            # The person's own words: never in Holos's role (Part E #62 (3))
            messages += [Turn("user", f"My profile notes: {run.profile.notes.strip()}"),
                         Turn("assistant", "Noted.")]
        said = run.tools.said
        for turn in run.history:
            text = turn.content
            if turn.role == "user":
                text = f"[{when_text(turn.ts, run.tools.tz, said)} · already answered] {text}"
            messages.append(Turn(turn.role, text))
        messages.append(Turn("user", run.message, tuple(run.images)))
        messages.append(Turn("holos", self._note(run)))
        return messages

    def _note(self, run: AgentRun) -> str:
        """Per-turn context (Part D: 46 of 374 replies covered another coach's area, 5
        came back in English to someone writing Hindi or Hinglish)."""
        note = f"Holos note: {STYLE_NOTE[writing_style(run.message)]}"
        if run.now:
            note += f" {run.now}"
        if run.others:
            # Live, 10 Nov 2026: "the exercise coach can help with tomorrow's workout"
            names = " and ".join(AREA[a] for a in run.others)
            one = len(run.others) == 1
            note += (f" The {names} {'coach is' if one else 'coaches are'} answering the "
                     f"rest of this message: answer only the {AREA[self.domain]} part. "
                     f"Don't mention {'that coach' if one else 'them'} or their part: "
                     f"{'its answer appears' if one else 'their answers appear'} next to "
                     f"yours.")
        if run.crisis_recent and self.domain == "mental":
            note += " " + CRISIS_NOTE
        return note

    def _room_to_retry(self, run: AgentRun, took: float, speed: Speed) -> bool:
        """Time for a retry the size of the first try, measured, not a fixed figure; a
        try that failed fast says little, so never less than a short answer's p50."""
        need = max(took, speed.p50) * RETRY_TIME_RATIO + TIMEOUT_OVERSHOOT_S
        return run.deadline - self.clock() >= need

    def _time_left(self, run: AgentRun, speed: Speed) -> bool:
        return run.deadline - self.clock() >= speed.p95 + TIMEOUT_OVERSHOOT_S


_NO_PROFILE = UserProfile(condition_ids=[], allergen_tags=[], diet_tags=[], notes="")


def _staged(run: AgentRun) -> dict[str, Any]:
    """What the gate needs of the turn's entries: what was logged, whether a card waits
    (Part E #52), and whether it is the repeat card (Part E #73)."""
    staged = run.tools.staged_writes
    return {"logged": [w.args.model_dump(mode="json") for w in staged],
            "held": bool(staged) and (run.tools.untrusted or any(w.waits for w in staged)),
            "repeat": any(w.repeat_of is not None for w in staged)}


def _profile_text(profile: UserProfile | None) -> str:
    """The checked fields only, from fixed lists; the person's free notes go in their
    own turn (C.9)."""
    if profile is None:
        return "The person's profile: none yet (a guest)."
    lines = [
        f"conditions: {', '.join(profile.condition_ids) or 'none'}",
        f"allergies: {', '.join(profile.allergen_tags) or 'none'}",
        f"diet: {', '.join(profile.diet_tags) or 'none'}",
    ]
    return "The person's profile. " + "; ".join(lines) + "."


def _blocked(gated: GateResult) -> str:
    return "; ".join(sorted({f"{d.reason} ({', '.join(d.offending_items)})"
                             for d in gated.decisions if d.action == "block"}))


def decisions_of(gated: GateResult) -> list[schemas.Decision]:
    return [schemas.Decision(action=d.action, rule_id=d.rule_id,
                             rules_version=d.rules_version, reason=d.reason,
                             offending_items=list(d.offending_items))
            for d in gated.decisions]


async def _read(run: AgentRun, reply: BaseModel) -> ReadResult:
    """What the reply's prose recommends, by sentence, when the run has a reader."""
    if run.read is None:
        return None
    content = reply.model_dump(mode="json")
    texts = [content.get("summary"), content.get("follow_up"), *(content.get("notes") or []),
             *(item.get("note") for item in content.get("items") or [])]
    return await run.read([t for t in texts if t])


def error_code(exc: ProviderError) -> AgentError:
    if isinstance(exc, AccountFailure):  # also a breaker it left open
        return "service_unavailable"
    if isinstance(exc, MalformedOutput):
        return "malformed"
    if isinstance(exc, OverBudget):
        return "cap_reached"
    if isinstance(exc, NoCapacity):
        return "busy"
    return "unavailable"

