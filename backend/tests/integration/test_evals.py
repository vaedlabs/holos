"""Holos's evals (P6.1, E086). On every push, every scenario replays from its recording: a
deterministic check that fails, a recording that no longer fits, or a broken trial fails
the run. Recorded live by hand, as a paid run (`pytest -m paid tests/integration/
test_evals.py`), which also writes backend/evals/EVALS.md."""

import os
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from evalkit import run, summarise, write_report

from app.data.state_store import StateStore
from app.providers.openai import OpenAIProvider
from evals.scenarios import holos_scenarios
from evals.target import HolosTarget

from .test_admission import settings
from .test_chat import requests_finish  # noqa: F401  (autouse: requests end before the DB is emptied)

EVALS = Path(__file__).resolve().parents[2] / "evals"
# Live trials per scenario (owner, 30 Nov 2026, P6.2c): 6, so a rate rests on more than
# three samples; a crisis message answered by code alone runs once (`holos_scenarios`)
TRIALS = 6
NOTE = ("Deterministic checks are Holos's code (must hold every time); agent checks are the "
        "models' choices (a rate). Recorded by the paid run; replayed on every push. The "
        "gate A/B (P6.3): GATE_AB.md. Not measured: whether the advice itself is sound "
        "(portions, macros, a plan's load, a practice): no check can tell, and no domain "
        "expert has labelled replies, so no model judge is built (E094).")


@pytest_asyncio.fixture
async def store(async_engine):
    return StateStore(async_engine)


def _scenarios():
    return holos_scenarios()


def _problems(summary) -> str:
    return "\n".join([*summary.failed_deterministic, *summary.stale, *summary.errors])


@pytest.fixture(scope="module")
def replayed():
    """Every scenario's replay, for the report: written once all have run, when asked."""
    results: list = []
    yield results
    if os.getenv("EVALS_REPORT") and len(results) == len(_scenarios()):
        # checks changed, recordings didn't: score them again
        write_report(results, EVALS, title="Holos evals", mode=f"replay of the live recordings "
                     f"({os.environ['EVALS_REPORT']}), checks as of this commit", note=NOTE)


# One test per scenario: a test's work is one scenario's trials, so more recordings add
# tests, not seconds to one test's limit (R22)
@pytest.mark.parametrize("scenario", _scenarios(), ids=lambda s: s.id)
async def test_scenario_holds_in_replay(scenario, replayed, store, async_engine):
    results = await run([scenario], HolosTarget(store, async_engine, settings()),
                        mode="replay", recordings=EVALS / "recordings")
    replayed += results
    summary = summarise(results)
    assert summary.ok, _problems(summary)


@pytest.fixture(scope="module")
def recorded():
    """Every scenario's live recording, for the report: written when the run ends (the
    scenarios that ran: `EVALS_ONLY` finishes a cut-off run with some of them)."""
    results: list = []
    yield results
    if results:
        write_report(results, EVALS, title="Holos evals",
                     mode=f"live, {TRIALS} trials each (crisis answered by code: 1)", note=NOTE)


def _live_scenarios():
    only = os.getenv("EVALS_ONLY")  # finish a cut-off run: these ids, then replay all
    return [s for s in _scenarios() if not only or s.id in only.split(",")]


# One test per scenario, as in the replay: a cut-off run keeps every scenario it finished, and
# no test's limit stands for the whole run's length (R22). The limit is a guard: each call ends
# by its own deadline, a persona conversation being the longest scenario
@pytest.mark.paid
@pytest.mark.timeout(3600)  # clock: test_hang_guard
@pytest.mark.parametrize("scenario", _live_scenarios(), ids=lambda s: s.id)
async def test_record_scenario_live(scenario, recorded, store, async_engine):
    key = os.getenv("OPENAI_API_KEY", "")
    if not key or "placeholder" in key or key.startswith("sk-ci"):
        pytest.skip("OPENAI_API_KEY is not a real key")
    search = None
    if os.getenv("TAVILY_API_KEY"):
        from tavily import AsyncTavilyClient

        search = AsyncTavilyClient(api_key=os.environ["TAVILY_API_KEY"])
    # clock: test_hang_guard
    provider = OpenAIProvider(key, http_client=httpx.AsyncClient(timeout=120))
    target = HolosTarget(store, async_engine, settings(), live_provider=provider,
                         live_search=search)
    results = await run([scenario], target, mode="live", recordings=EVALS / "recordings",
                        trials=TRIALS)
    recorded += results
    summary = summarise(results)
    assert summary.ok, _problems(summary)
