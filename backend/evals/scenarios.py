"""Holos's scenarios: every YAML file in scenarios/, each with the checks every Holos turn
must pass added (`checks.DEFAULTS`) when it doesn't name them itself."""

from pathlib import Path

from evalkit import Scenario, load_scenarios

from .checks import CHECKS, DEFAULTS

HERE = Path(__file__).parent / "scenarios"


def holos_scenarios(folder: Path = HERE) -> list[Scenario]:
    out = []
    for scenario in load_scenarios(sorted(folder.glob("*.yaml")), CHECKS):
        named = {c.name for c in scenario.expect}
        extra = tuple(check() for check in DEFAULTS if check.name not in named)
        out.append(scenario.model_copy(update={"expect": (*scenario.expect, *extra)}))
    return out
