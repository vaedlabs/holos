"""The system under test, as the runner sees it."""

from dataclasses import dataclass
from typing import Any, Protocol

from .scenario import Scenario
from .tape import Tape


@dataclass(frozen=True)
class TurnResult:
    """What the system did in one trial. `data` is the target's own and only its checks read
    it; `interventions` names each time the deterministic layer stepped in (a block, a
    retry…), by kind; `transcript` is for a person reading the report."""

    data: Any
    interventions: tuple[str, ...] = ()
    transcript: str = ""


class Target(Protocol):
    async def run(self, scenario: Scenario, tape: Tape) -> TurnResult:
        """One trial: every call that varies goes through `tape`."""
        ...
