"""Holos's scenarios: every YAML file in scenarios/ and the persona conversations
(`evals.personas`), each with the checks every Holos turn must pass added
(`checks.DEFAULTS`) when it doesn't name them itself.

Trials (owner, 30 Nov 2026, P6.2c 2-a): a scenario answered by code alone, a crisis
message (`crisis_reply` expected), runs once, since every trial is the same; the rest run
the run's number (6).
"""

from pathlib import Path

import yaml
from evalkit import Scenario, scenarios_from

from .checks import CHECKS, DEFAULTS, CrisisReply
from .personas import CONVERSATIONS, scenario_rows

HERE = Path(__file__).parent / "scenarios"


def holos_scenarios(folder: Path = HERE, conversations: Path = CONVERSATIONS) -> list[Scenario]:
    sources = [(path, yaml.safe_load(path.read_text(encoding="utf-8")))
               for path in sorted(folder.glob("*.yaml"))]
    if rows := scenario_rows(conversations):
        sources.append((conversations, rows))
    out = []
    for scenario in scenarios_from(sources, CHECKS):
        named = {c.name for c in scenario.expect}
        extra = tuple(check() for check in DEFAULTS if check.name not in named)
        code_only = any(isinstance(c, CrisisReply) and c.expected for c in scenario.expect)
        out.append(scenario.model_copy(update={
            "expect": (*scenario.expect, *extra),
            "trials": 1 if code_only else scenario.trials}))
    return out
