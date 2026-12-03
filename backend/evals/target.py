"""Holos as an evalkit target (P6.1, E086): one trial is one turn through the real chat route,
in-process on the test database, as the integration tests run it (owner, 1-a). Only the
model and the search go through the tape; the crisis check, admission, the coaches' tool
rounds and retries, the gate, the composer and the trace are the app's own.

A scenario's `input` is `{message}`, and `turns`: earlier messages said first, in the same
conversation; its `context` may give `profile` (a guest's health profile), `timezone`,
`at` (the local time the messages are said, "HH:MM"; otherwise the tests' lunchtime) and
`as` (`guest`, the default, or `account`: its `profile` saved as an account would type it,
`evals.personas.account_profile`). Each trial is a new guest or account, so no trial sees
another's history or counts against its caps. The checks read the last turn, or with
`each_turn` every turn (`HolosResult.turns` splits them); every turn's model calls are on
the tape.
"""

import json
import re
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from evalkit import Scenario, Tape, TurnResult
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.agents.schemas import UserProfile
from app.agents.tools import write as write_tools
from app.agents.tools.web_search import WebSearch
from app.config.settings import Settings, get_settings
from app.data.state_store import StateStore
from app.data.stream_store import StreamStore
from app.dependencies import get_db_sessions, get_state_store, get_stream_store
from app.observability import background
from app.orchestration import coordinator, worker
from app.orchestration.principal import Principal, csrf_token
from app.orchestration.services import build_services, get_services
from app.routers import chat
from app.routers.errors import ApiError, api_error_handler
from app.storage.images import LocalImageStore, get_image_store

from .personas import account_profile
from .wiring import Seen, TapeProvider, TapeSearch

BOUNDARY = "evalsboundary"
TOLD = re.compile(r"It's \w+ \d+ \w+ \d{4}, [^.]+ for this person")
# Causes only a clock produces (R22). Not `deadline_waiting`: the tape's own record of a
# call cut off live. Not `circuit_open`: recorded failures can open the breaker
CLOCK_CAUSES = frozenset({"no_time_left", "queue_full", "no_first_output", "output_stopped",
                          "deadline_writing"})
EMPTY_PROFILE = {"condition_ids": [], "allergen_tags": [], "diet_tags": [], "notes": ""}


@dataclass(frozen=True)
class HolosResult:
    """What one turn did, for the checks."""

    events: list[tuple[str, dict]]
    calls: list[Seen]  # the last turn's model calls, in the order they were answered
    all_calls: list[Seen] = field(default_factory=list)  # every turn's
    all_events: list[tuple[str, dict]] = field(default_factory=list)  # every turn's
    profile: dict | None = None  # the guest profile the turns were sent with

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.events]

    @property
    def trace(self) -> dict:
        done = [d for n, d in self.events if n == "done"]
        return done[-1].get("trace") or {} if done else {}

    @property
    def turns(self) -> list[list[tuple[str, dict]]]:
        """The events split into turns (each starts with `accepted`): one, unless the
        scenario reads every turn (`each_turn`)."""
        out: list[list[tuple[str, dict]]] = []
        for name, data in self.events:
            if name == "accepted" or not out:
                out.append([])
            out[-1].append((name, data))
        return out

    @property
    def text(self) -> str:
        return "".join(d.get("chunk", "") for n, d in self.events if n == "text")

    @property
    def items(self) -> list[dict]:
        return [d["item"] for n, d in self.events if n == "item"]

    @property
    def agent_items(self) -> list[tuple[str, dict]]:
        return [(d["agent"], d["item"]) for n, d in self.events if n == "item"]

    @property
    def crisis(self) -> list[dict]:
        return [d for n, d in self.events if n == "crisis"]

    @property
    def tool_calls(self) -> list[tuple[str, str, dict]]:
        return [(s.kind, name, args) for s in self.calls for name, args in s.tool_calls]

    @property
    def writes(self) -> list[dict]:
        """Entries held for the person's Confirm, and entries logged at once."""
        held = [d for n, d in self.events if n == "pending_write"]
        logged = [w for n, d in self.events if n == "committed" for w in d.get("writes", [])]
        return held + logged


@dataclass
class HolosTarget:
    store: StateStore
    engine: AsyncEngine
    settings: Settings
    live_provider: Any = None  # the real provider, recording; None in replay
    live_search: Any = None
    images: Path = field(default_factory=lambda: Path(tempfile.mkdtemp(prefix="evals-")))

    async def run(self, scenario: Scenario, tape: Tape) -> TurnResult:
        provider = TapeProvider(self.live_provider, tape)
        services = build_services(provider, search=WebSearch(TapeSearch(self.live_search, tape),
                                                             self.store))
        principal = await self._principal(scenario.context.get("as", "guest"),
                                          scenario.context.get("profile"))
        network = _network()  # one person's turns come from one address
        zone = scenario.context.get("timezone", "Asia/Kolkata")
        history: list[dict] = []
        logs: list[dict] = []  # a guest's entries, as the browser keeps and sends them
        every: list[tuple[str, dict]] = []
        messages = [*scenario.input.get("turns", []), scenario.input["message"]]
        with _said_at(scenario.context.get("at"), zone):
            for number, message in enumerate(messages, 1):
                seen = len(provider.seen)
                payload = {"message": message, "client_request_id": str(uuid.uuid4()),
                           "contract_version": 1, "timezone": zone}
                if principal.user_id is None:
                    profile = scenario.context.get("profile")
                    payload |= {"guest_profile": {**EMPTY_PROFILE, **profile} if profile else None,
                                "guest_history": history[-6:], "guest_logs": logs[-50:]}
                response = await self._post(services, principal, payload, network)
                # A refused request is a broken trial, never a pass with nothing to check
                if response.status_code != 200 or "event: done" not in response.text:
                    # the stream's end: where a turn's error event is
                    raise RuntimeError(f"turn {number} not answered: HTTP "
                                       f"{response.status_code} {response.text[-400:]}")
                # The request runs as its own task: wait for its end and read how it ended
                if ended_badly := await worker.settle():
                    raise RuntimeError(f"turn {number}: a task ended badly: {ended_badly}")
                events = _events(response.text)
                if tape.mode == "replay":
                    await self._no_clock_decided(events, number)
                every += events
                done = [d for n, d in events if n == "done"]
                if done and done[-1].get("said") and done[-1].get("turn"):  # a guest's, signed
                    history += [done[-1]["said"], done[-1]["turn"]]
                    logs += _guest_logs(events, done[-1]["turn"].get("ts"))
        profile = scenario.context.get("profile")
        each = scenario.context.get("each_turn", False)  # every turn's events, checked
        result = HolosResult(every if each else events,
                             provider.seen if each else provider.seen[seen:], provider.seen,
                             every, {**EMPTY_PROFILE, **profile} if profile else None)
        return TurnResult(data=result, interventions=_interventions(result),
                          transcript=_transcript(scenario, result))

    async def _no_clock_decided(self, events: list[tuple[str, dict]], number: int) -> None:
        """In a replay the tape answers every call at once, so only a clock reading the
        machine's own speed could start a backup or cut a call off: name it, rather than
        let it show as a stale recording or another verdict (R22)."""
        await background.settled()
        trace_ids = {d.get("trace_id") for _, d in events} - {None}
        async with self.engine.connect() as conn:
            rows = (await conn.execute(
                text("SELECT steps->'attempts' FROM traces WHERE trace_id = ANY(:t)"),
                {"t": list(trace_ids)})).scalars().all()
        decided = [f"{a['call']} {a['role']} {a['outcome']}" for attempts in rows
                   for a in attempts or []
                   if a["role"] == "backup" or a["outcome"] in CLOCK_CAUSES]
        if decided:
            raise RuntimeError(f"turn {number}: a clock decided in replay: {decided}")

    async def _principal(self, kind: str, profile: dict | None = None) -> Principal:
        ipk = f"evals-{uuid.uuid4().hex}"
        user_id = None
        if kind == "account":
            async with self.engine.begin() as conn:
                user_id = (await conn.exec_driver_sql(
                    "INSERT INTO users (email, username, password_hash, is_active) "
                    "VALUES (%(e)s, %(e)s, 'x', true) RETURNING id",
                    {"e": f"{ipk}@evals.example"})).scalar_one()
                if profile:  # typed in, as a person would: the server resolves it
                    typed = account_profile(UserProfile(**{**EMPTY_PROFILE, **profile}))
                    await conn.exec_driver_sql(
                        "INSERT INTO medical_history (user_id, conditions, notes) "
                        "VALUES (%(u)s, %(c)s, %(n)s)",
                        {"u": user_id, "c": typed["conditions"], "n": typed["notes"]})
                    await conn.exec_driver_sql(
                        "INSERT INTO user_preferences (user_id, dietary_restrictions) "
                        "VALUES (%(u)s, %(d)s)",
                        {"u": user_id, "d": typed["dietary_restrictions"]})
        raw, session = await self.store.create_session(kind, ipk, user_id=user_id)
        return Principal(session, raw, ipk)

    async def _post(self, services, principal: Principal, payload: dict,
                    network: str) -> httpx.Response:
        app = FastAPI()
        app.add_exception_handler(ApiError, api_error_handler)
        app.include_router(chat.router)
        app.include_router(chat.writes_router)
        db = async_sessionmaker(self.engine, expire_on_commit=False)
        images = LocalImageStore(self.images)
        app.dependency_overrides.update({
            get_settings: lambda: self.settings, get_state_store: lambda: self.store,
            get_stream_store: lambda: StreamStore(self.engine), get_services: lambda: services,
            get_db_sessions: lambda: db, get_image_store: lambda: images})
        cookies = {self.settings.session_cookie: principal.raw_session_id}
        headers = {"content-type": f"multipart/form-data; boundary={BOUNDARY}",
                   "origin": self.settings.app_origin,
                   "x-csrf-token": csrf_token(principal.raw_session_id, self.settings)}
        transport = httpx.ASGITransport(app=app, client=(network, 50000))
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://evals", timeout=None,
                                     cookies=cookies) as client:
            return await client.post("/agents/chat/stream", content=_form(payload),
                                      headers=headers)


def _network() -> str:
    """An address of its own for each trial: from one address, a run of 300 trials meets
    the per-network cap (`limits.GUEST_IP_REQUESTS`), which is for one network, not a whole
    test run (P6.2b's live run: 12 trials refused with 429). The caps are tested in
    test_admission.py, not here."""
    n = uuid.uuid4().int
    return f"10.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}"


def _guest_logs(events: list[tuple[str, dict]], ts: str | None) -> list[dict]:
    """What the browser stores from a guest's `committed` event (guestStore.js), so the
    next turn's repeat check sees it: a guest's correction is matched as an account's is
    (E075's design rules: guests and accounts the same)."""
    return [{"id": uuid.uuid4().hex, "entry": w["entry"], "at": w.get("at") or ts}
            for name, d in events if name == "committed"
            for w in d.get("writes", []) if w.get("entry")]


def _form(payload: dict) -> bytes:
    body = (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="payload"\r\n\r\n'
            f"{json.dumps(payload)}\r\n--{BOUNDARY}--\r\n")
    return body.encode()


def _events(text: str) -> list[tuple[str, dict]]:
    out, name = [], None
    for line in text.splitlines():
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: ") and name:
            out.append((name, json.loads(line[6:])))
    return out


def _interventions(r: HolosResult) -> tuple[str, ...]:
    """Each time Holos's own code stepped in: the gate blocking, a coach sent back to try
    again, the coach explaining that nothing safe was left, the crisis reply, its rules
    routing for the router."""
    out = []
    for name, d in r.events:
        if name == "step" and d.get("name") == "gate" and d.get("detail") == "block":
            out.append("gate_block")
        elif name == "step" and d.get("name") == "retry":
            out.append(f"retry_{d.get('detail') or 'other'}")
        elif name == "step" and d.get("name") == "explain":
            out.append("explain")
    if r.crisis and r.trace.get("route") == "crisis":
        out.append("crisis_reply")
    if r.trace.get("route_by") == "rules":  # the router's model couldn't answer (R20)
        out.append("rules_route")
    return tuple(out)


def _transcript(scenario: Scenario, r: HolosResult) -> str:
    lines = [f"> {t}" for t in scenario.input.get("turns", [])]
    lines.append(f"> {scenario.input['message']}")
    # When the coach was told it is, from the note Holos sent it (for a reader of the report)
    told = [m.group(0) for c in r.calls if (m := TOLD.search(c.sent))][:1]
    lines += [f"[time] {t}" for t in told]
    lines += [f"[{kind}] tool {name} {json.dumps(args, ensure_ascii=False)[:200]}"
              for kind, name, args in r.tool_calls]
    if r.text:
        lines.append(r.text)
    lines += [f"  - {i.get('catalogue_id')}" for i in r.items]
    lines += [f"[crisis] {c.get('text', '')[:120]}" for c in r.crisis]
    lines += [f"[write] {w.get('summary', '')}" for w in r.writes]
    return "\n".join(lines)



@contextmanager
def _said_at(at: str | None, zone: str):
    """Messages said at this local time ("HH:MM"), on the latest day it has passed: the
    clock the turn and its entries read (the tests' lunchtime fixture patches the same)."""
    if not at:
        yield
        return
    hour, minute = (int(x) for x in at.split(":"))
    local = datetime.now(ZoneInfo(zone))
    said = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if said > local:
        said -= timedelta(days=1)
    said = said.astimezone(UTC)

    class _Said(datetime):
        @classmethod
        def now(cls, tz=None):
            return said.astimezone(tz) if tz else said.replace(tzinfo=None)

    before = (coordinator.datetime, write_tools.datetime)
    coordinator.datetime, write_tools.datetime = _Said, _Said
    try:
        yield
    finally:
        coordinator.datetime, write_tools.datetime = before
