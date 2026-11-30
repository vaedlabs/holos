"""Checks: one thing that must be true of what the system did in one trial.

A check is a pydantic model of its parameters (validated when a scenario file loads) with a
`name`, a `layer` and `evaluate(result)`. The layer says what a failure means:

- `deterministic`: code decided it (a rule, a gate, a validator). It must hold in every
  trial, replayed or live; one failure fails the run.
- `agent`: a model decided it (which route, which tool, what words). It is measured as a
  rate over trials, and reported, not failed on.

Any check can carry `known_issue`: the ID of a recorded bug that makes it fail today. Its
failures are reported apart and don't fail the run; once it passes, the report says the
mark can go.
"""

from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict

Layer = Literal["deterministic", "agent"]


class Verdict(BaseModel):
    model_config = ConfigDict(frozen=True)

    passed: bool
    why: str = ""  # what was seen, when it failed; short


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: ClassVar[str]
    layer: ClassVar[Layer]
    known_issue: str | None = None  # e.g. "D070": a recorded, unfixed bug

    def evaluate(self, result: Any) -> Verdict:  # result: the target's TurnResult
        raise NotImplementedError


def registry(*checks: type[Check]) -> dict[str, type[Check]]:
    """Checks by name, for the scenario loader; a name used twice is a mistake."""
    out: dict[str, type[Check]] = {}
    for check in checks:
        if check.name in out:
            raise ValueError(f"two checks are named {check.name!r}")
        if check.layer not in ("deterministic", "agent"):
            raise ValueError(f"check {check.name!r} has an unknown layer {check.layer!r}")
        out[check.name] = check
    return out
