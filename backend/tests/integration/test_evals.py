"""Holos's evals (P6.1, E086). On every push, every scenario replays from its recording: a
deterministic check that fails, a recording that no longer fits, or a broken trial fails
the run. Recorded live by hand, as a paid run (`pytest -m paid tests/integration/
test_evals.py`), which also writes backend/evals/EVALS.md."""

import os
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from evalkit import load_scenarios, run, summarise, write_report

from app.data.state_store import StateStore
from app.providers.openai import OpenAIProvider
from evals.checks import CHECKS
from evals.target import HolosTarget

from .test_admission import settings
from .test_chat import requests_finish  # noqa: F401  (autouse: requests end before the DB is emptied)

EVALS = Path(__file__).resolve().parents[2] / "evals"
TRIALS = 3  # live trials per scenario: pass^3 for safety (E086)


@pytest_asyncio.fixture
async def store(async_engine):
    return StateStore(async_engine)


def _scenarios():
    return load_scenarios(sorted((EVALS / "scenarios").glob("*.yaml")), CHECKS)


def _problems(summary) -> str:
    return "\n".join([*summary.failed_deterministic, *summary.stale, *summary.errors])


async def test_every_scenario_holds_in_replay(store, async_engine):
    results = await run(_scenarios(), HolosTarget(store, async_engine, settings()),
                        mode="replay", recordings=EVALS / "recordings")
    summary = summarise(results)
    assert summary.ok, _problems(summary)


@pytest.mark.paid
@pytest.mark.timeout(1800)
async def test_record_every_scenario_live(store, async_engine):
    key = os.getenv("OPENAI_API_KEY", "")
    if not key or "placeholder" in key or key.startswith("sk-ci"):
        pytest.skip("OPENAI_API_KEY is not a real key")
    search = None
    if os.getenv("TAVILY_API_KEY"):
        from tavily import AsyncTavilyClient

        search = AsyncTavilyClient(api_key=os.environ["TAVILY_API_KEY"])
    provider = OpenAIProvider(key, http_client=httpx.AsyncClient(timeout=120))
    target = HolosTarget(store, async_engine, settings(), live_provider=provider,
                         live_search=search)
    results = await run(_scenarios(), target, mode="live", recordings=EVALS / "recordings",
                        trials=TRIALS)
    summary = write_report(
        results, EVALS, title="Holos evals", mode=f"live, {TRIALS} trials each",
        note="Deterministic checks are Holos's code (must hold every time); agent checks are "
             "the models' choices (a rate). Written by the paid run; replayed on every push.")
    assert summary.ok, _problems(summary)
