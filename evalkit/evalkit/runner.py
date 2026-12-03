"""Runs scenarios against a target: live (recording each trial) or in replay.

    results = await run(scenarios, target, mode="replay", recordings=Path("recordings"))

Live, each scenario runs `trials` times and each trial's calls are saved as
`<recordings>/<scenario id>/trial-<n>.jsonl`. In replay, every recorded trial is replayed; a
scenario with no recording is stale.
"""

import traceback
from dataclasses import dataclass, field
from pathlib import Path

from .checks import Verdict
from .scenario import Scenario
from .tape import Mode, Recorder, Replayer, Stale
from .target import Target, TurnResult


@dataclass
class TrialResult:
    trial: int
    verdicts: list[Verdict] = field(default_factory=list)  # in the scenario's `expect` order
    interventions: tuple[str, ...] = ()
    transcript: str = ""
    stale: str | None = None  # the recording no longer fits: not a pass, not a fail
    error: str | None = None  # the target or a check broke
    changed: list[str] = field(default_factory=list)  # calls whose request changed since

    @property
    def passed(self) -> bool:
        return (self.stale is None and self.error is None and bool(self.verdicts)
                and all(v.passed for v in self.verdicts))


@dataclass
class ScenarioResult:
    scenario: Scenario
    trials: list[TrialResult]


async def run(scenarios: list[Scenario], target: Target, *, mode: Mode, recordings: Path,
              trials: int = 3) -> list[ScenarioResult]:
    if trials < 1:
        raise ValueError("trials must be at least 1")
    out = []
    for scenario in scenarios:
        folder = recordings / scenario.id
        if mode == "live":
            k = scenario.trials or trials
            results = [await _live(scenario, target, folder, n) for n in range(1, k + 1)]
            for old in folder.glob("trial-*.jsonl"):  # an earlier run's extra trials
                if _number(old) > k:
                    old.unlink()
        else:
            files = sorted(folder.glob("trial-*.jsonl"), key=_number)
            results = ([await _replay(scenario, target, f) for f in files]
                       or [TrialResult(1, stale="no recording: run it live first")])
        out.append(ScenarioResult(scenario, results))
    return out


async def _live(scenario: Scenario, target: Target, folder: Path, n: int) -> TrialResult:
    tape = Recorder()
    trial = await _trial(scenario, target, tape, n)
    tape.save(folder / f"trial-{n}.jsonl")
    return trial


async def _replay(scenario: Scenario, target: Target, path: Path) -> TrialResult:
    tape = Replayer.load(path)
    trial = await _trial(scenario, target, tape, _number(path))
    tape.finish()
    trial.changed = list(tape.changed)
    # A call not in the recording wins: the system may have caught the raise, the tape knows.
    # Calls merely left unmade after the target's own error are its consequence: the error
    # names the cause (R22: "recorded calls not made" had hidden it)
    if tape.problem is not None and (trial.error is None or tape.raised):
        trial.stale, trial.error = tape.problem, None
    return trial


async def _trial(scenario: Scenario, target: Target, tape, n: int) -> TrialResult:
    try:
        result: TurnResult = await target.run(scenario, tape)
    except Stale as exc:
        return TrialResult(n, stale=str(exc))
    except Exception:
        return TrialResult(n, error=_short(traceback.format_exc()))
    verdicts = []
    for check in scenario.expect:
        try:
            verdicts.append(check.evaluate(result.data))
        except Exception as exc:
            verdicts.append(Verdict(passed=False, why=f"the check raised {exc!r}"[:300]))
    return TrialResult(n, verdicts, result.interventions, result.transcript)


def _number(path: Path) -> int:
    return int(path.stem.rsplit("-", 1)[-1])


def _short(text: str, lines: int = 6) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])
