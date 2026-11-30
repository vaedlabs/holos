"""evalkit: scenario evals for an LLM application, with no knowledge of the application.

    checks = registry(MyCheck, ...)
    scenarios = load_scenarios(Path("scenarios").glob("*.yaml"), checks)
    results = await run(scenarios, MyTarget(), mode="replay", recordings=Path("recordings"))
    summary = write_report(results, Path("."), title="Evals", mode="replay")
    assert summary.ok

A target runs one trial and routes every call that varies (models, search) through the tape
it is given, which records it live and hands it back in replay. Checks are deterministic
(must always hold) or agent (a rate over trials). See each module for the details.
"""

from .checks import Check, Layer, Verdict, registry
from .metrics import CheckRate, Summary, summarise
from .report import write_report
from .runner import ScenarioResult, TrialResult, run
from .scenario import Scenario, ScenarioError, load_scenarios, scenarios_from
from .tape import Mode, RecordedFailure, Recorder, Replayer, Stale, Tape
from .target import Target, TurnResult

__all__ = [
    "Check", "CheckRate", "Layer", "Mode", "RecordedFailure", "Recorder", "Replayer",
    "Scenario", "ScenarioError", "ScenarioResult", "Stale", "Summary", "Tape", "Target",
    "TrialResult", "TurnResult", "Verdict", "load_scenarios",
    "scenarios_from", "registry", "run", "summarise",
    "write_report",
]
