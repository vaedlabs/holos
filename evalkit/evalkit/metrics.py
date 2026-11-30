"""What the results add up to.

- A trial passes when every check passed and it was neither stale nor broken.
- Per scenario, over its k trials: **pass@k**, at least one trial passed; **pass^k**, every
  trial passed (Anthropic, "Demystifying evals for AI agents"). Here k is the number of
  trials run, so both are exact, not estimated. A scenario that passed some trials but not
  all **varies**: pass@k minus pass^k over the scenarios is how much the system varies.
- Per check, its pass rate over every trial it was evaluated in, by layer.
- The **intervention rate**: the share of trials where the deterministic layer stepped in,
  and the count of each kind.
- The run is **ok** when no deterministic check failed, no trial was stale and nothing broke.
  A check marked `known_issue` that fails is listed under known issues instead; one that
  passes in every trial is listed as fixed, so its mark can go.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .runner import ScenarioResult


@dataclass(frozen=True)
class CheckRate:
    name: str
    layer: str
    passed: int
    total: int

    @property
    def rate(self) -> float:
        return self.passed / self.total if self.total else 0.0


@dataclass
class Summary:
    scenarios: int = 0
    trials: int = 0
    pass_at_k: float = 0.0
    pass_hat_k: float = 0.0
    varies: list[str] = field(default_factory=list)  # scenario IDs
    checks: list[CheckRate] = field(default_factory=list)
    intervened: int = 0  # trials where the deterministic layer stepped in
    interventions: Counter = field(default_factory=Counter)
    stale: list[str] = field(default_factory=list)  # "scenario trial n: why"
    errors: list[str] = field(default_factory=list)
    failed_deterministic: list[str] = field(default_factory=list)
    known: list[str] = field(default_factory=list)  # failures of a check marked known_issue
    fixed: list[str] = field(default_factory=list)  # marked known_issue, yet always passing

    @property
    def ok(self) -> bool:
        return not (self.stale or self.errors or self.failed_deterministic)

    @property
    def intervention_rate(self) -> float:
        return self.intervened / self.trials if self.trials else 0.0

    @property
    def variation(self) -> float:
        return self.pass_at_k - self.pass_hat_k


def summarise(results: list[ScenarioResult]) -> Summary:
    s = Summary(scenarios=len(results))
    counts: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    any_pass = all_pass = 0
    for r in results:
        sid = r.scenario.id
        _marked(r, s)
        passes = [t.passed for t in r.trials]
        any_pass += any(passes)
        all_pass += all(passes)
        if any(passes) and not all(passes):
            s.varies.append(sid)
        for t in r.trials:
            s.trials += 1
            if t.stale:
                s.stale.append(f"{sid} trial {t.trial}: {t.stale}")
                continue
            if t.error:
                s.errors.append(f"{sid} trial {t.trial}: {t.error.splitlines()[-1]}")
                continue
            if t.interventions:
                s.intervened += 1
                s.interventions.update(t.interventions)
            for check, verdict in zip(r.scenario.expect, t.verdicts, strict=True):
                key = (check.name, check.layer)
                counts[key][1] += 1
                counts[key][0] += verdict.passed
                if verdict.passed:
                    continue
                line = f"{sid} trial {t.trial}: {check.name}: {verdict.why}"
                if check.known_issue:
                    s.known.append(f"{line} (known: {check.known_issue})")
                elif check.layer == "deterministic":
                    s.failed_deterministic.append(line)
    if results:
        s.pass_at_k = any_pass / len(results)
        s.pass_hat_k = all_pass / len(results)
    by_layer = sorted(counts.items(), key=lambda item: (item[0][1], item[0][0]))
    s.checks = [CheckRate(name, layer, p, n) for (name, layer), (p, n) in by_layer]
    return s


def _marked(r: ScenarioResult, s: Summary) -> None:
    """A check marked known_issue that passed in every trial that ran: the bug is fixed."""
    ran = [t for t in r.trials if not t.stale and not t.error]
    for i, check in enumerate(r.scenario.expect):
        if check.known_issue and ran and all(t.verdicts[i].passed for t in ran):
            s.fixed.append(f"{r.scenario.id}: {check.name} passes now; remove "
                           f"known_issue {check.known_issue}")
