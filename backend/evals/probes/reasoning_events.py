"""Every stream event of a coach's first call, timed, with and without reasoning summaries
(R24, paid: about 30 calls, under $0.10).

    cd backend && PYTHONPATH=../evalkit conda run -n holos python -m evals.probes.reasoning_events \
        --per-coach 5 --out ../reasoning-probe.jsonl

R24 asks whether a model call's stall can be told by events instead of time: does the
stream send anything while the model reasons (`reasoning.summary: auto` turns on summary
events), how long are its gaps, and how soon does `response.created` arrive? Each message
from the evals (routed to one coach) is sent as that coach's first call, its system
prefix, read-only tools and reply schema, two ways at once: as today ("plain") and with
summaries ("summary"). Nothing cuts a call off. One line per call to `--out` (JSONL), each
event's type and time from the send included, and a summary at the end.
"""

import argparse
import asyncio
import json
import os
import random
import statistics
import time
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

from app.agents.base import BaseAgent
from app.agents.mental import MentalAgent
from app.agents.nutrition import NutritionAgent
from app.agents.physical import PhysicalAgent
from app.orchestration.budget import PRICES
from app.providers import Turn
from app.providers.openai import OUTPUT_EVENTS, OpenAIProvider
from evals.scenarios import holos_scenarios

NO_DEADLINE_S = 120
COACHES: dict[str, type[BaseAgent]] = {
    "physical": PhysicalAgent, "nutrition": NutritionAgent, "mental": MentalAgent}
SUMMARY_EVENTS = frozenset({"response.reasoning_summary_text.delta",
                            "response.reasoning_summary_part.added"})


class RecordingProvider(OpenAIProvider):
    """Builds the request exactly as the app does, then records every event's time."""

    def __init__(self, api_key: str, http_client: httpx.AsyncClient, summary: bool):
        super().__init__(api_key, http_client)
        self.summary = summary
        self.events: list[tuple[str, float]] = []
        self.start = 0.0

    async def _stream(self, request: dict[str, Any], progress: Any, opened: Any) -> Any:
        if self.summary:
            request["reasoning"] = {**request["reasoning"], "summary": "auto"}
        self.start = time.monotonic()
        async with await self._client.responses.create(**request) as stream:
            self.events.append(("headers", time.monotonic() - self.start))
            opened(stream.response.headers.get("x-request-id"))
            async for event in stream:
                self.events.append((event.type, time.monotonic() - self.start))
                if event.type in ("response.completed", "response.incomplete"):
                    return event.response
                if event.type in ("response.failed", "error"):
                    raise RuntimeError(f"stream {event.type}")
        raise RuntimeError("stream ended without a reply")


def messages(per_coach: int) -> list[tuple[str, str]]:
    """(coach, message) from the evals: scenarios routed to that coach (alone or with others)."""
    by_coach: dict[str, list[str]] = {c: [] for c in COACHES}
    for s in holos_scenarios():
        routes = [c for c in s.expect if c.name == "route"]
        agents = getattr(routes[0], "agents", None) if routes else None
        for coach in agents or ():
            if coach in by_coach:
                by_coach[coach].append(s.input["message"])
    rng = random.Random(24)
    return [(c, m) for c, got in by_coach.items()
            for m in rng.sample(got, min(per_coach, len(got)))]


def first(events: list[tuple[str, float]], kinds: frozenset[str] | set[str]) -> float | None:
    return next((t for k, t in events if k in kinds), None)


def gaps(times: list[float]) -> float:
    return max((b - a for a, b in zip(times, times[1:], strict=False)), default=0.0)


def cost(tokens_in: int, cached: int, tokens_out: int, model: str) -> float:
    p = PRICES[model]
    usd = (p.input * (tokens_in - cached) + p.cached_input * cached
           + p.output * tokens_out) / Decimal(1_000_000)
    return float(usd)


async def call(api_key: str, client: httpx.AsyncClient, coach: str, text: str, arm: str,
               step: int) -> dict:
    provider = RecordingProvider(api_key, client, summary=arm == "summary")
    agent = COACHES[coach](llm=None)  # type: ignore[arg-type]  # only its prompt and tools
    options = replace(type(agent).options(), timeout_s=NO_DEADLINE_S)
    row: dict[str, Any] = {"step": step, "arm": arm, "coach": coach, "model": options.model,
                           "at": datetime.now(UTC).isoformat()}
    try:
        result = await provider.generate(
            [Turn("user", text)], options=options, system=agent.system,
            tools=agent.read_specs or None, schema=agent.schema)
        u = result.usage
        row |= {"ok": True, "request_id": result.request_id,
                "tokens": [u.tokens_in, u.cached_tokens, u.tokens_out, u.reasoning_tokens],
                "usd": round(cost(u.tokens_in, u.cached_tokens, u.tokens_out,
                                  options.model), 6)}
    except Exception as exc:  # measured, not handled: the kind of failure is the data
        row |= {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    ev = provider.events
    all_times = [t for k, t in ev if k != "headers"]
    out_at = first(ev, OUTPUT_EVENTS)
    before_output = [t for t in all_times if out_at is None or t <= out_at]
    row |= {
        "headers": first(ev, {"headers"}),
        "created": first(ev, {"response.created"}),
        "first_summary": first(ev, SUMMARY_EVENTS),
        "first_output": out_at,
        "total": round(ev[-1][1], 3) if ev else None,
        "summary_events": sum(k in SUMMARY_EVENTS for k, _ in ev),
        # The longest silence before output (while reasoning) and over the whole call
        "max_gap_before_output": round(gaps(before_output), 3),
        "max_gap": round(gaps(all_times), 3),
        "events": [[k, round(t, 3)] for k, t in ev],
    }
    return row


def quantiles(values: list[float]) -> str:
    if not values:
        return "none"
    v = sorted(values)
    q = statistics.quantiles(v, n=100, method="inclusive") if len(v) > 1 else v * 99
    return f"p50 {q[49]:.2f}s p90 {q[89]:.2f}s max {v[-1]:.2f}s"


def summary(rows: list[dict]) -> str:
    lines = []
    for arm in ("plain", "summary"):
        got = [r for r in rows if r["arm"] == arm]
        ok = [r for r in got if r["ok"]]
        timed = [r for r in got if r["events"]]  # a reply that failed its schema still streamed
        lines.append(f"{arm}: n={len(got)} failed={len(got) - len(ok)} "
                     f"usd={sum(r.get('usd', 0) for r in ok):.4f} (successful calls only)")
        for key in ("headers", "created", "first_summary", "first_output",
                    "max_gap_before_output", "max_gap", "total"):
            vals = [r[key] for r in timed if r.get(key) is not None]
            lines.append(f"  {key:22} {quantiles(vals)}")
        lines.append(f"  summary events per call: {[r['summary_events'] for r in timed]}")
        if ok:
            lines.append(f"  reasoning tokens: {[r['tokens'][3] for r in ok]}")
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--per-coach", type=int, default=5)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    load_dotenv(".env")
    api_key = os.environ["OPENAI_API_KEY"]
    rows: list[dict] = []
    async with httpx.AsyncClient(timeout=NO_DEADLINE_S + 10) as client:
        with args.out.open("a", encoding="utf-8") as out:
            # One message at a time: the two arms race each other, not other messages
            for step, (coach, text) in enumerate(messages(args.per_coach)):
                got = await asyncio.gather(
                    call(api_key, client, coach, text, "plain", step),
                    call(api_key, client, coach, text, "summary", step))
                for row in got:
                    rows.append(row)
                    out.write(json.dumps(row) + "\n")
                out.flush()
                print(f"{step} {coach}: " + " ".join(
                    f"{r['arm']} first_output={r.get('first_output')} "
                    f"gap={r.get('max_gap_before_output')}" for r in got), flush=True)
    print(summary(rows))


if __name__ == "__main__":
    asyncio.run(main())
