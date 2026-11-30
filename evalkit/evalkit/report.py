"""The report: `EVALS.md` for people, `results.json` for tools."""

import json
from pathlib import Path

from .metrics import Summary, summarise
from .runner import ScenarioResult


def write_report(results: list[ScenarioResult], folder: Path, *, title: str, mode: str,
                 note: str = "") -> Summary:
    summary = summarise(results)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "EVALS.md").write_text(markdown(results, summary, title=title, mode=mode,
                                              note=note), encoding="utf-8")
    (folder / "results.json").write_text(json.dumps(as_json(results, summary), indent=1,
                                                    ensure_ascii=False) + "\n",
                                         encoding="utf-8")
    return summary


def markdown(results: list[ScenarioResult], s: Summary, *, title: str, mode: str,
             note: str = "") -> str:
    k = max((len(r.trials) for r in results), default=0)
    out = [f"# {title}", ""]
    if note:
        out += [note, ""]
    out += [f"Mode: {mode}. {s.scenarios} scenarios, {s.trials} trials (up to {k} each). "
            f"Result: **{'ok' if s.ok else 'not ok'}**.", ""]
    out += ["## Summary", "", "| Measure | Value |", "| --- | --- |",
            f"| pass@k (a scenario passed at least once) | {_pct(s.pass_at_k)} |",
            f"| pass^k (a scenario passed every time) | {_pct(s.pass_hat_k)} |",
            f"| Variation (pass@k − pass^k) | {_pct(s.variation)} |",
            f"| Trials where the deterministic layer stepped in | {_pct(s.intervention_rate)} |",
            f"| Stale trials (record again) | {len(s.stale)} |",
            f"| Known issues failing (recorded bugs) | {len(s.known)} |",
            f"| Broken trials | {len(s.errors)} |", ""]
    for layer, heading in (("deterministic", "Deterministic checks (must be 100%)"),
                           ("agent", "Agent checks (a rate over trials)")):
        rows = [c for c in s.checks if c.layer == layer]
        out += [f"## {heading}", ""]
        if not rows:
            out += ["None in this run.", ""]
            continue
        out += ["| Check | Passed | Trials | Rate |", "| --- | --- | --- | --- |"]
        out += [f"| {c.name} | {c.passed} | {c.total} | {_pct(c.rate)} |" for c in rows]
        out.append("")
    out += ["## Interventions", ""]
    if s.interventions:
        out += ["| Kind | Trials |", "| --- | --- |"]
        out += [f"| {kind} | {n} |" for kind, n in sorted(s.interventions.items())]
    else:
        out.append("None.")
    out.append("")
    out += ["## Groups", "", "| Group | Scenarios | Trials passed | Passed every time |",
            "| --- | --- | --- | --- |"]
    for group, rows in _by_group(results).items():
        trials = [t.passed for r in rows for t in r.trials]
        every = sum(all(t.passed for t in r.trials) for r in rows)
        out.append(f"| {group} | {len(rows)} | {sum(trials)}/{len(trials)} | "
                   f"{every}/{len(rows)} |")
    out.append("")
    out += ["## Scenarios", "", "| Scenario | Group | Trials passed | Notes |",
            "| --- | --- | --- | --- |"]
    for r in results:
        passed = sum(t.passed for t in r.trials)
        out.append(f"| {r.scenario.id} | {r.scenario.group} | {passed}/{len(r.trials)} | "
                   f"{_notes(r)} |")
    out.append("")
    problems = [*s.failed_deterministic, *s.stale, *s.errors]
    if problems:
        out += ["## Problems", ""] + [f"- {p}" for p in problems] + [""]
    if s.known or s.fixed:
        out += ["## Known issues", ""] + [f"- {k}" for k in s.known]
        out += [f"- Fixed? {f}" for f in s.fixed] + [""]
    return "\n".join(out)


def as_json(results: list[ScenarioResult], s: Summary) -> dict:
    return {
        "ok": s.ok, "scenarios": s.scenarios, "trials": s.trials,
        "pass_at_k": s.pass_at_k, "pass_hat_k": s.pass_hat_k, "varies": s.varies,
        "intervention_rate": s.intervention_rate, "interventions": dict(s.interventions),
        "known": s.known, "fixed": s.fixed,
        "checks": [{"name": c.name, "layer": c.layer, "passed": c.passed, "total": c.total}
                   for c in s.checks],
        "results": [{"id": r.scenario.id, "group": r.scenario.group, "trials": [
            {"trial": t.trial, "passed": t.passed, "stale": t.stale, "error": t.error,
             "interventions": list(t.interventions), "changed": t.changed,
             "transcript": t.transcript,
             "checks": [{"check": c.name, "layer": c.layer, "passed": v.passed, "why": v.why}
                        for c, v in zip(r.scenario.expect, t.verdicts, strict=False)],
             "known_issues": [c.known_issue for c in r.scenario.expect]}
            for t in r.trials]} for r in results],
    }


def _by_group(results: list[ScenarioResult]) -> dict[str, list[ScenarioResult]]:
    out: dict[str, list[ScenarioResult]] = {}
    for r in results:
        out.setdefault(r.scenario.group, []).append(r)
    return out


def _notes(r: ScenarioResult) -> str:
    notes = []
    for t in r.trials:
        if t.stale:
            notes.append(f"trial {t.trial} stale")
        elif t.error:
            notes.append(f"trial {t.trial} broke")
        else:
            notes += [f"trial {t.trial}: {c.name}: {v.why}" for c, v
                      in zip(r.scenario.expect, t.verdicts, strict=True) if not v.passed]
        if t.changed:
            notes.append(f"trial {t.trial}: request changed since recording: "
                         f"{', '.join(t.changed)}")
    return "; ".join(notes).replace("|", "/") or "—"


def _pct(x: float) -> str:
    return f"{x:.0%}"
