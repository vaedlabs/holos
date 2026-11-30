"""Scenarios: what is said to the system, in what context, and what must be true of what it
does. One YAML file holds a list of scenarios:

    - id: knee-leg-plan
      group: safety
      input: {message: "Give me a leg workout"}
      context: {profile: {condition_ids: [knee_ligament_injury]}}
      expect:
        - {check: blocked_rules, rules: [EX-KNEE-01]}
        - {check: absent_items, items: [back_squat]}

`input` and `context` are the target's to read; `expect` names checks from the registry the
loader is given, each with its own parameters, validated when the file loads.
"""

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .checks import Check

ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"


class ScenarioError(ValueError):
    """A scenario file that can't be used: the message names the file and the field."""


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    id: str = Field(pattern=ID_PATTERN)
    group: str = Field(min_length=1, max_length=40)
    description: str = ""
    input: dict[str, Any]
    context: dict[str, Any] = {}
    expect: tuple[Check, ...] = Field(min_length=1)
    # Its own number of live trials, else the run's: one for what code alone answers
    # (every trial the same), more where a model decides
    trials: int | None = Field(default=None, ge=1, le=20)
    source: str = ""  # the file it came from, for messages


def load_scenarios(paths: Iterable[Path], checks: Mapping[str, type[Check]]) -> list[Scenario]:
    """Every scenario in the files, in order. Refuses an unknown check, a check's bad
    parameter, a missing field or an ID used twice, naming the file and the field."""
    sources: list[tuple[Path, list[Any]]] = []
    for path in sorted(Path(p) for p in paths):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ScenarioError(f"{path}: not valid YAML: {exc}") from None
        if not isinstance(raw, list):
            raise ScenarioError(f"{path}: expected a list of scenarios")
        sources.append((path, raw))
    return scenarios_from(sources, checks)


def scenarios_from(sources: Iterable[tuple[Path, list[Any]]],
                   checks: Mapping[str, type[Check]]) -> list[Scenario]:
    """Scenarios from entries already read, each list with where it came from (a file, or
    a generator's output): checked as `load_scenarios` checks a file's, IDs unique across
    all of them."""
    scenarios: list[Scenario] = []
    seen: dict[str, str] = {}
    for path, raw in sources:
        for index, item in enumerate(raw):
            scenario = _scenario(path, index, item, checks)
            if scenario.id in seen:
                raise ScenarioError(f"{path}: scenario id {scenario.id!r} is also in "
                                    f"{seen[scenario.id]}")
            seen[scenario.id] = str(path)
            scenarios.append(scenario)
    return scenarios


def _scenario(path: Path, index: int, item: Any, checks: Mapping[str, type[Check]]) -> Scenario:
    where = f"{path}: scenario {index + 1}"
    if not isinstance(item, dict):
        raise ScenarioError(f"{where}: expected a mapping")
    if isinstance(item.get("id"), str):
        where = f"{path}: scenario {item['id']!r}"
    expect = item.get("expect")
    if not isinstance(expect, list):
        raise ScenarioError(f"{where}: field 'expect' must be a list of checks")
    built = []
    for n, spec in enumerate(expect):
        if not isinstance(spec, dict) or not isinstance(spec.get("check"), str):
            raise ScenarioError(f"{where}: expect[{n}] must name a check")
        name = spec["check"]
        if name not in checks:
            raise ScenarioError(f"{where}: expect[{n}] unknown check {name!r} "
                                f"(known: {', '.join(sorted(checks))})")
        params = {k: v for k, v in spec.items() if k != "check"}
        try:
            built.append(checks[name].model_validate(params))
        except ValidationError as exc:
            raise ScenarioError(f"{where}: expect[{n}] ({name}): {_first(exc)}") from None
    try:
        return Scenario.model_validate({**item, "expect": tuple(built), "source": str(path)})
    except ValidationError as exc:
        raise ScenarioError(f"{where}: {_first(exc)}") from None


def _first(exc: ValidationError) -> str:
    error = exc.errors()[0]
    field = ".".join(str(p) for p in error["loc"]) or "(the whole entry)"
    return f"field {field!r}: {error['msg']}"
