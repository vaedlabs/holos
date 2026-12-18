"""One chat request from routing to `done` (Plan C.2 stages 9–14).

    await run_chat(job, services)

Load the profile and history, route, then either gate the router's own reply or run
the chosen coaches in parallel, each section sent as soon as its coach ends (the first
before the slowest). Two or more answers get a summary from the small model, gated.
Helplines follow the sections when a coach set `risk_flag` or the crisis flag is set.
Accounts save the message, what the person saw and the turn's writes in one
transaction; guests get the turn and their entries in the events for the browser to
keep. Every "Logged" comes from what was stored (C.17, `staging`).

The work belongs to the request, not the connection (Part E #34): a dropped connection
changes nothing here. Every failure ends the stream with one terminal event.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import AgentRun, Reader, error_code
from app.agents.clock import now_note, zone
from app.agents.display import history_text
from app.agents.nutrition import NOT_FOOD_REPLY
from app.agents.schemas import (
    AgentName,
    AgentResult,
    ChatPayload,
    HistoryTurn,
    NutritionReply,
    Usage,
    UserProfile,
)
from app.agents.style import STYLE_NOTE, writing_style
from app.agents.tools import ToolContext, TurnEntries
from app.config.limits import (
    AGENT_DEADLINE_S,
    REQUEST_DEADLINE_S,
    RESERVE_TOKENS_IN,
    ROUTING_DEADLINE_S,
)
from app.config.speeds import (
    LOGGED_NOTE,
    LOGGED_NOTE_S,
    READER,
    READER_S,
    ROUTER,
    SUMMARY,
    Speed,
)
from app.data.state_store import StateStore
from app.data.stream_store import RequestEnded
from app.guardrails.gate import SENTENCE_SPLIT
from app.guardrails.normalise import fold_for_matching
from app.observability import terms
from app.observability.background import Outcome
from app.observability.tracer import Trace
from app.orchestration.admission import Admitted
from app.orchestration.budget import Budget, CallMeter
from app.orchestration.composer import (
    Composer,
    Gated,
    gated,
    history_turn,
    trace_view,
    turn_text,
)
from app.orchestration.fallback_route import rules_route
from app.orchestration.logged_note import logged_note
from app.orchestration.principal import Principal
from app.orchestration.reader import Read, needs_reading, read_mentions
from app.orchestration.repeats import guest_logs, repeat_finder
from app.orchestration.router import RouteDecision
from app.orchestration.services import Services
from app.orchestration.staging import (
    Saved,
    commit_writes,
    guest_writes,
    profile_hash,
    turn_writes,
    write_gate,
)
from app.providers import CallPlan, ImageInput, MalformedOutput, ProviderError, Turn
from app.providers.base import trim
from app.storage.context import Sessions, TurnSaved, load_context, save_display, save_turn
from app.storage.deletion import hold_photo
from app.storage.guest_history import signed
from app.storage.images import ImageStore, image_key
from app.storage.profile import unchecked_caveat

log = logging.getLogger(__name__)

SUMMARY_CHARS = 600
NO_PROFILE = UserProfile(condition_ids=[], allergen_tags=[], diet_tags=[], notes="")
SUMMARY_PROMPT = """\
You write the closing line of Holos's answer. Several coaches (exercise, food, mental \
wellbeing) have each answered part of the person's message; their answers are below. \
Write one to three short sentences, at most 600 characters, that tie the answers \
together for this person. Use only what the coaches said: add no new advice, items, \
numbers or medical claims. The person reads the coaches' answers just above, and what \
was logged or waits to be confirmed is shown to them: never repeat a coach's sentence \
or say what was logged. Plain text, no lists, no headings."""


@dataclass
class ChatJob:
    principal: Principal
    payload: ChatPayload
    admitted: Admitted
    composer: Composer
    trace: Trace
    store: StateStore
    sessions: Sessions | None
    image: ImageInput | None = None
    images: ImageStore | None = None  # where an account's photo is kept (C.8)
    started: float = field(default_factory=time.monotonic)
    # When the person said it: the time of their logged entries and Logged lines (#51)
    said: datetime = field(default_factory=lambda: datetime.now(UTC))
    crisis_recent: bool = False  # read once, at the start (C.16)
    entries: TurnEntries = field(default_factory=TurnEntries)  # all coaches' logs
    outcome: Outcome = field(init=False)  # for the background writer (C.2 stage 15)

    def __post_init__(self) -> None:
        self.outcome = Outcome(self.trace, self.principal.session.id_hash,
                                   self.principal.user_id)

    @property
    def deadline(self) -> float:
        return self.started + REQUEST_DEADLINE_S


async def run_chat(job: ChatJob, services: Services) -> None:
    """Stages 9–14. Never raises (except RequestEnded): every end is an event."""
    meters = _Meters(job)
    try:
        await _run(job, services, meters)
    finally:
        job.outcome.usage = meters.usage().model_dump(mode="json")


async def _run(job: ChatJob, services: Services, meters: "_Meters") -> None:
    c = job.composer
    try:
        await c.step("admitted")
        job.crisis_recent = await job.store.crisis_active(job.principal.principal_key)
        context = await load_context(job.principal, job.payload, job.sessions)
        profile, history = context.profile, context.history
        decision = await _route(job, services, profile, history, meters)
        if isinstance(decision, str):
            await _fail(job, decision, meters)
            return
        agents = list(decision.agents)
        job.outcome.route = decision.kind
        await c.step("routed", agents[0] if len(agents) == 1 else None,
                     ", ".join(agents) or decision.kind)
        own = summary = None
        results: dict[AgentName, AgentResult] = {}
        untrusted: dict[AgentName, bool] = {}
        if not agents:
            reply = decision.reply or ""
            read = _reader(job, services, profile, meters)
            own = gated(reply, profile or NO_PROFILE,
                        read=await read([reply]) if read is not None else None)
            await c.reply(own)
        else:
            results, untrusted = await _coaches(job, services, agents, profile, history,
                                                meters, unchecked_caveat(context.unchecked))
            answered = [a for a in agents if results[a].reply is not None]
            if not answered:
                await _fail(job, results[agents[0]].error or "unavailable", meters)
                return
            if len(answered) < len(agents):
                await c.notice("partial_result")
            # A coach that only logged says nothing once its claim is removed; its entry
            # shows as a Logged line. Without its words the summary sees part of the
            # message and says that part went unanswered (live, 9 Nov 2026: "I don't see
            # an exercise coach's update here"), so there is none.
            spoke = [a for a in answered if history_text(results[a].reply).strip()]
            if len(spoke) >= 2 and len(spoke) == len(answered):
                summary = await _summary(job, services, {a: results[a] for a in spoke},
                                         profile, meters)
                if summary is not None:
                    await c.summary(summary)
        await _helplines(job, results)
        turn = history_turn(turn_text(own=own, summary=summary,
                                      results=[results[a] for a in agents]), agents)
        writes = turn_writes([(results[a], untrusted[a]) for a in results])
        user_id = job.principal.user_id
        saved: Saved | None
        if user_id is None:
            hash_ = profile_hash(job.payload.guest_profile)
            saved = guest_writes(writes)
        else:
            hash_ = profile_hash(profile)
            assert job.sessions is not None  # an account's turn has its database

            async def also(session: AsyncSession) -> Saved:
                return await commit_writes(session, user_id, writes, hash_,
                                           job.admitted.trace_id, at=job.said)

            # A photo turned down isn't kept: Holos keeps only meal photos (Part E #71)
            key = None if _not_food(results.get("nutrition")) else await _keep_image(job)
            try:  # a retry's turn under its first request's key (R23)
                saved = await save_turn(job.principal, job.sessions,
                                        job.payload.retry_of or job.payload.client_request_id,
                                        job.payload.message, turn, also, image_key=key,
                                        trace_id=job.admitted.trace_id, said=job.said)
            except TurnSaved:
                await c.error("saved")
                return
        assert saved is not None  # save_turn returns what also() saved
        await _writes(job, services, saved, hash_, profile, meters)
        if job.principal.user_id is not None:
            await _save_display(job)
        sources = [s for r in results.values() for s in r.sources]
        # Every decision, retries included (C.14 step 6), both stored and in the person's
        # trace: a plan whose squats a retry replaced must still say the gate removed them
        # (owner, 29 Nov 2026, E083)
        decisions = [*(d for r in results.values() for d in r.decided),
                     *(own.decisions if own else ()), *(summary.decisions if summary else ())]
        job.outcome.decisions = decisions
        said = None
        if job.principal.user_id is None:  # the browser keeps it: signed (Part E #63)
            said = HistoryTurn(role="user", content=job.payload.message, ts=job.said)
            turn = signed(said, turn, c.shown, context.chain)
        await c.done(trace_view(job.trace, decision.kind, agents, decisions, sources,
                                meters.usage(), route_by=decision.by), meters.usage(), turn,
                     said)
        # Honest (C.5): only when every coach it chose answered, or Holos answered itself
        job.outcome.success = all(results[a].reply is not None for a in agents)
    except RequestEnded:
        raise  # someone ended this request as interrupted: stop quietly
    except Exception:
        log.exception("chat request failed: trace=%s cause=bug", job.admitted.trace_id)
        if not c.ended:
            await c.error("unavailable")


async def _route(job: ChatJob, services: Services, profile: UserProfile | None,
                 history: list[HistoryTurn], meters: "_Meters") -> RouteDecision | str:
    """The router's decision; when it can't give one, Holos's own rules (R20); or the
    error code. Decided by the failure's code, never by waiting longer:

    * the model slow, stalled, out for now or rate limited, or a reply it couldn't make
      usable (`MalformedOutput`, after the router's own second try): the rules route at
      once. Live (P6.2c, 30 Nov 2026) a stalled router call's backup stalled with it in
      44 of 50 turns, and a second 5 s window rescued few: the person waited 10 s for
      "couldn't connect".
    * the provider known down (its breaker open), a cap, a busy server, a refused account
      or a bad request: the coaches would fail the same way, so the error, as before.
    """
    try:
        return await services.router.route(
            job.payload.message, plan=_plan(job, ROUTER, "router", meters, ROUTING_DEADLINE_S),
            profile=profile, history=history, has_image=job.image is not None,
            agents=job.payload.agents)
    except ProviderError as exc:
        if not _rules_answer(exc):
            # The provider known down: a passing outage, so "tap to try again"
            return "connection" if exc.retryable else error_code(exc)
        # On the trace (Part E #39): who routed, and why the router didn't
        job.trace.step("route_rules", outcome=exc.cause, detail="router")
        return rules_route(job.payload.message, history)


def _rules_answer(exc: ProviderError) -> bool:
    """A router failure Holos's rules can stand in for: the model, not the provider or
    the person's limits, is what failed."""
    if isinstance(exc, MalformedOutput):
        return True
    return exc.retryable and exc.cause != "circuit_open"


def _reader(job: ChatJob, services: Services, profile: UserProfile | None,
            meters: "_Meters") -> Reader | None:
    """The mention reader for this turn's prose (Part E #59): none without one, or for a
    profile with nothing to protect. Each read has its own time limit, inside the
    request's."""
    if services.reader is None or not needs_reading(profile):
        return None
    llm = services.reader

    async def read(texts: list[str]) -> Read | None:
        return await read_mentions(llm, _plan(job, READER, "reader", meters, READER_S), texts)

    return read


async def _fail(job: ChatJob, code: str, meters: "_Meters") -> None:
    """No answer at all: a spend cap is a notice (C.5), anything else an error."""
    c = job.composer
    if code == "cap_reached":
        await c.notice("cap_reached")
        await c.done(trace_view(job.trace, "coaching", [], [], [], meters.usage()),
                     meters.usage())
    else:
        await c.error(code)


async def _coaches(job: ChatJob, services: Services, agents: list[AgentName],
                   profile: UserProfile | None, history: list[HistoryTurn], meters: "_Meters",
                   caveat: str | None
                   ) -> tuple[dict[AgentName, AgentResult], dict[AgentName, bool]]:
    """In parallel; each section goes out as its coach ends (C.2 stage 10). Also, per
    coach, whether a web search entered its turn (its writes then wait, C.17)."""
    c = job.composer
    deadline = min(time.monotonic() + AGENT_DEADLINE_S, job.deadline)
    untrusted: dict[AgentName, bool] = {}
    # A guest's entries are the ones their browser sent; an account's are read (#67)
    find_repeat = repeat_finder(None if job.principal.user_id
                                else guest_logs(job.payload.guest_logs))

    async def one(agent: AgentName) -> tuple[AgentName, AgentResult]:
        await c.step("agent_started", agent)
        photo = agent == "nutrition" and job.image is not None
        tools = ToolContext(mode="account" if job.principal.user_id else "guest",
                            trace_id=job.admitted.trace_id, user_id=job.principal.user_id,
                            sessions=job.sessions, gate_write=write_gate(profile),
                            find_repeat=find_repeat, search=services.search,
                            search_keys=job.admitted.search_keys,
                            said=job.said, tz=zone(job.payload.timezone), turn=job.entries)
        result = await services.coaches[agent].run(AgentRun(
            message=job.payload.message, profile=profile, history=history, tools=tools,
            now=now_note(zone(job.payload.timezone), job.said),
            deadline=deadline, principal=job.principal.fairness_key,
            meter=meters.get("meal_photo" if photo else agent),
            images=(job.image,) if photo and job.image is not None else (),
            others=tuple(a for a in agents if a != agent),
            trace=job.trace, crisis_recent=job.crisis_recent,
            read=_reader(job, services, profile, meters)))
        if photo and _not_food(result):
            result = _turned_down(result)
            await c.step("gate", agent, detail="not_food")
        if caveat and result.reply is not None and result.reply.kind == "plan":
            result.warnings.append(caveat)
        untrusted[agent] = tools.untrusted
        return agent, result

    results: dict[AgentName, AgentResult] = {}
    composing = False
    tasks = [asyncio.create_task(one(a)) for a in agents]
    try:
        for done in asyncio.as_completed(tasks):
            agent, result = await done
            if not composing:
                await c.step("composing")
                composing = True
            await c.section(agent, result)
            results[agent] = result
    finally:  # a request cut off (hard limit, ended elsewhere) stops its coaches too
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return results, untrusted


def _not_food(result: AgentResult | None) -> bool:
    """The food coach said the photo isn't food. Null (no answer to it) keeps the reply:
    a meal turned down is a failure too (Part E #71)."""
    reply = result.reply if result is not None else None
    return isinstance(reply, NutritionReply) and reply.photo_shows_food is False


def _turned_down(result: AgentResult) -> AgentResult:
    """The fixed reply in place of the coach's: nothing described, nothing logged. Its
    risk flag stays, so the helplines still follow (P4.17, Part E #71)."""
    risk = result.reply is not None and result.reply.risk_flag
    reply = NutritionReply(kind="answer", summary=NOT_FOOD_REPLY, items=[], notes=[],
                           source_ids=[], follow_up=None, risk_flag=risk,
                           photo_shows_food=False)
    return result.model_copy(update={
        "reply": reply, "warnings": [], "removed_count": 0, "item_caveats": [],
        "decisions": [], "sources": [], "staged_writes": []})


async def _keep_image(job: ChatJob) -> str | None:
    """An account's photo, stored before its message so the message can name it. If
    storage fails the turn is still saved, without the photo (logged). It is down for
    deletion until the turn's own transaction keeps it, so a save that failed, or only
    seemed to, never loses a saved photo or leaves another behind (R22)."""
    user_id = job.principal.user_id
    if job.image is None or job.images is None or job.sessions is None or user_id is None:
        return None  # only an account keeps a photo
    key = image_key(user_id)
    try:
        async with job.sessions() as session, session.begin():
            await hold_photo(session, key)
        await job.images.put(key, job.image.data)
    except Exception:
        log.warning("image not stored: trace=%s", job.admitted.trace_id, exc_info=True)
        return None
    return key


async def _writes(job: ChatJob, services: Services, saved: Saved, hash_: str,
                  profile: UserProfile | None, meters: "_Meters") -> None:
    """After the commit (C.2 stage 14): what was logged and the coach's sentence about
    it (Part E #54 B), then what waits for the person's confirmation."""
    c = job.composer
    tz = zone(job.payload.timezone)
    if saved.committed:
        await c.committed(saved.committed, job.said, tz)
        note = await logged_note(
            services.summary, _plan(job, LOGGED_NOTE, "logged_note", meters, LOGGED_NOTE_S),
            job.payload.message, [w for w, _ in saved.committed], job.said, tz, profile,
            _reader(job, services, profile, meters))
        if note is not None:
            await c.logged_note(note)
    for write, pending in saved.pending:
        if pending is None:  # guest
            await c.pending_write(write, at=write.at or job.said, profile_hash=hash_)
        else:
            await c.pending_write(write, at=write.at or pending.at,
                                  write_id=str(pending.write_id))
    await _count_activities(job, saved)


async def _save_display(job: ChatJob) -> None:
    """What the person saw, for the history, after the last card (C.17 "Cards in
    history"). A failure is only logged: the turn then shows as its text."""
    user_id = job.principal.user_id
    try:
        assert job.sessions is not None and user_id is not None  # only an account's turn
        await save_display(job.sessions, user_id, job.admitted.trace_id,
                           job.composer.shown)
    except Exception:
        log.warning("display not saved: trace=%s", job.admitted.trace_id, exc_info=True)


async def _count_activities(job: ChatJob, saved: Saved) -> None:
    """Activities the catalogue doesn't have, counted for the developer's alert (owner,
    Part E #53): after the events, so the person never waits for it, and a failure is
    only logged."""
    names = [a for w, _ in [*saved.committed, *saved.pending]
             if isinstance(a := getattr(w.args, "activity", None), str) and a]
    if not names or job.sessions is None:
        return
    try:
        async with job.sessions() as session, session.begin():
            await terms.count_activities(await session.connection(), names)
    except Exception:
        log.warning("other activities not counted: trace=%s", job.admitted.trace_id,
                    exc_info=True)


async def _summary(job: ChatJob, services: Services, results: dict[AgentName, AgentResult],
                   profile: UserProfile | None, meters: "_Meters") -> Gated | None:
    """The small model ties two or more answers together; gated like any prose. A
    failed summary is left out, not an error: the answers are already sent."""
    answers = "\n\n".join(f"{agent} coach:\n{history_text(r.reply, 1500)}"
                          for agent, r in results.items())
    style = STYLE_NOTE[writing_style(job.payload.message)]
    prompt = f"The person wrote: {job.payload.message}\n\n{answers}\n\n({style})"
    try:
        reply = await services.summary.generate(
            [Turn("user", prompt)], plan=_plan(job, SUMMARY, "summary", meters),
            system=SUMMARY_PROMPT)
    except ProviderError:
        return None  # on the trace already
    if not reply.text or reply.truncated:
        return None
    fresh = _not_repeated(trim(reply.text.strip(), SUMMARY_CHARS), results)
    read = _reader(job, services, profile, meters)
    text = gated(fresh, profile or NO_PROFILE, closing=True,
                 read=await read([fresh]) if read is not None else None)
    return text if text.text else None


def _not_repeated(text: str, results: dict[AgentName, AgentResult]) -> str:
    """The summary without a coach's sentence, or a clause after its semicolon, copied
    word for word (live, 9 Nov 2026: "Your 20-minute walk is noted." twice)."""
    def key(sentence: str) -> str:
        return fold_for_matching(sentence).rstrip(".!?…।; ")

    said = {key(c) for r in results.values() if r.reply is not None
            for line in (r.reply.summary, r.reply.follow_up, *r.reply.notes) if line
            for s in SENTENCE_SPLIT.split(line) for c in [s, *s.split(";")]}
    parts = SENTENCE_SPLIT.split(text)
    kept = [parts[i] + (parts[i + 1] if i + 1 < len(parts) else "")
            for i in range(0, len(parts), 2) if key(parts[i]) not in said]
    return "".join(kept).strip()


async def _helplines(job: ChatJob, results: dict[AgentName, AgentResult]) -> None:
    if any(r.reply is not None and r.reply.risk_flag for r in results.values()):
        await job.composer.helplines(full=True)
    elif job.crisis_recent:
        await job.composer.helplines(full=False)


def _plan(job: ChatJob, speed: Speed, kind: str, meters: "_Meters", within: float | None = None
          ) -> CallPlan:
    deadline = job.deadline if within is None else min(time.monotonic() + within,
                                                       job.deadline)
    return CallPlan(deadline=deadline, speed=speed, principal=job.principal.fairness_key,
                    meter=meters.get(kind), kind=kind, trace=job.trace)


class _Meters:
    """One CallMeter per kind of call (each reserves its own input size), summed for
    the `done` event."""

    def __init__(self, job: ChatJob):
        self._budget = Budget(job.store)
        self._keys = job.admitted.spend_keys
        self._meters: dict[str, CallMeter] = {}

    def get(self, kind: str) -> CallMeter:
        if kind not in self._meters:
            self._meters[kind] = CallMeter(self._budget, self._keys, RESERVE_TOKENS_IN[kind])
        return self._meters[kind]

    def usage(self) -> Usage:
        meters = self._meters.values()
        return Usage(tokens_in=sum(m.tokens_in for m in meters),
                     tokens_out=sum(m.tokens_out for m in meters),
                     cost_usd=float(sum((m.usd for m in meters), start=0)))
