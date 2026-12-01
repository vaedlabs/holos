"""How long the router's call takes to start answering, live, with no deadline (R20, paid).

    cd backend && PYTHONPATH=../evalkit conda run -n holos python -m evals.probes.router_latency \
        --minutes 30 --out ../router-probe.jsonl

Each step sends the router's own request (its prompt, schema and options, a real message
from the evals) three ways at once: the router's model, the same request again to the same
model (does a stall hit both, so a backup can't help?), and an older model of the same kind
(does it stall at the same moments?). Nothing cuts a call off: a stall runs to its end, so
its true length is measured. One step every `--every` seconds, one line per call to
`--out` (JSONL), and a summary at the end.
"""

import argparse
import asyncio
import json
import os
import random
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
from dotenv import load_dotenv

from app.agents.schemas import RouterReply
from app.orchestration.router import SYSTEM_PROMPT, profile_text
from app.orchestration.services import ROUTER_OPTIONS
from app.providers import GenerateOptions, Turn
from app.providers.openai import OpenAIProvider
from evals.scenarios import holos_scenarios

OTHER_MODEL = "gpt-5.6-luna"  # same family, a generation older (listed by /v1/models)
NO_DEADLINE_S = 60


def messages() -> list[str]:
    """Every message the evals send, crisis ones left out (the router never sees them)."""
    out = []
    for s in holos_scenarios():
        if any(c.name == "crisis_reply" and getattr(c, "expected", False) for c in s.expect):
            continue
        out += [*s.input.get("turns", []), s.input["message"]]
    return out


async def call(provider: OpenAIProvider, model: str, text: str, arm: str, step: int) -> dict:
    marks: dict[str, float] = {}
    start = time.monotonic()

    def opened(_request_id: str | None) -> None:
        marks.setdefault("opened", time.monotonic() - start)

    def progress(output: bool) -> None:
        if output:
            marks.setdefault("first_output", time.monotonic() - start)

    options = GenerateOptions(model=model, max_output_tokens=ROUTER_OPTIONS.max_output_tokens,
                              reasoning=ROUTER_OPTIONS.reasoning, timeout_s=NO_DEADLINE_S)
    row = {"step": step, "arm": arm, "model": model, "at": datetime.now(UTC).isoformat()}
    try:
        result = await provider.generate(
            [Turn("user", text)], options=options,
            system=f"{SYSTEM_PROMPT}\n\n{profile_text(None)}", schema=RouterReply,
            progress=progress, opened=opened)
        row |= {"ok": True, "request_id": result.request_id,
                "tokens": [result.usage.tokens_in, result.usage.cached_tokens,
                           result.usage.tokens_out]}
    except Exception as exc:  # measured, not handled: the kind of failure is the data
        row |= {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    row |= {k: round(v, 3) for k, v in marks.items()} | {
        "total": round(time.monotonic() - start, 3)}
    return row


def summary(rows: list[dict]) -> str:
    # Step 0 opens the connections (TLS): what a warm process never waits for
    lines = [f"step 0 (new connections): {[r.get('first_output') for r in rows if r['step'] == 0]}"]
    rows = [r for r in rows if r["step"] > 0]
    for arm in ("first", "twin", "other"):
        got = [r for r in rows if r["arm"] == arm]
        first = sorted(r["first_output"] for r in got if "first_output" in r)
        if not first:
            continue
        q = (statistics.quantiles(first, n=100, method="inclusive") if len(first) > 1
             else first * 99)
        slow = [f for f in first if f > 5]
        lines.append(f"{arm:5} n={len(got)} failed={sum(not r['ok'] for r in got)} first output "
                     f"p50 {q[49]:.2f}s p90 {q[89]:.2f}s p99 {q[98]:.2f}s max {first[-1]:.2f}s; "
                     f"over 5 s: {len(slow)} ({', '.join(f'{s:.1f}' for s in slow)})")
    by_step: dict[int, dict[str, float]] = {}
    for r in rows:
        by_step.setdefault(r["step"], {})[r["arm"]] = r.get("first_output", NO_DEADLINE_S)
    slow_first = [s for s in by_step.values() if s.get("first", 0) > 5]
    lines.append(f"steps where the first call was over 5 s: {len(slow_first)}; its twin over "
                 f"5 s too: {sum(s.get('twin', 0) > 5 for s in slow_first)}; the other model "
                 f"over 5 s too: {sum(s.get('other', 0) > 5 for s in slow_first)}")
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", type=float, default=30)
    parser.add_argument("--every", type=float, default=15)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    load_dotenv(".env")
    provider = OpenAIProvider(os.environ["OPENAI_API_KEY"],
                              http_client=httpx.AsyncClient(timeout=NO_DEADLINE_S + 10))
    texts, rows = messages(), []
    random.Random(20).shuffle(texts)
    end, step = time.monotonic() + args.minutes * 60, 0
    pending: set[asyncio.Task] = set()
    with args.out.open("a", encoding="utf-8") as out:
        async def run(n: int, text: str) -> None:
            got = await asyncio.gather(
                call(provider, ROUTER_OPTIONS.model, text, "first", n),
                call(provider, ROUTER_OPTIONS.model, text, "twin", n),
                call(provider, OTHER_MODEL, text, "other", n))
            for row in got:
                rows.append(row)
                out.write(json.dumps(row) + "\n")
            out.flush()
            print(" ".join(f"{r['arm']}={r.get('first_output', 'x')}" for r in got), flush=True)

        # A steady pace, like people sending turns: a slow reply never holds up the next step
        while time.monotonic() < end:
            task = asyncio.create_task(run(step, texts[step % len(texts)]))
            pending.add(task)
            task.add_done_callback(pending.discard)
            step += 1
            await asyncio.sleep(args.every)
        if pending:
            await asyncio.wait(pending)
    print(summary(rows))


if __name__ == "__main__":
    asyncio.run(main())
