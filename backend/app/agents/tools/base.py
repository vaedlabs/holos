"""What every tool shares: the per-request context, the gate hook and the tool spec.

The coordinator (Phase 4) builds one ToolContext per request. Tools in one round run
at the same time (Plan C.10), so read tools open their own database session from
`ctx.sessions` instead of sharing one.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.clock import UTC_ZONE
from app.agents.schemas import (
    Decision,
    RepeatOf,
    Source,
    StagedWrite,
    WriteKind,
    WriteWarning,
)
from app.data.state_store import SpendKey


@dataclass(frozen=True)
class GateResult:
    allowed: bool
    reason: str | None = None
    decisions: tuple[Decision, ...] = ()
    args: BaseModel | None = None  # the entry as the gate cleaned it (links, claims)
    warnings: tuple[WriteWarning, ...] = ()  # conflicts: the entry waits for confirmation


# Gates a write before it is staged: `orchestration.staging.write_gate` (Plan C.14, C.17).
GateHook = Callable[[WriteKind, BaseModel, "ToolContext"], Awaitable[GateResult]]


async def allow_all(kind: WriteKind, args: BaseModel, ctx: "ToolContext") -> GateResult:
    """For tests of the tools alone; a chat turn always sets the real gate."""
    return GateResult(allowed=True)


# Finds an entry already logged that a staged one repeats: `orchestration.repeats`
# (Plan C.17, Part E #67)
RepeatHook = Callable[[StagedWrite, "ToolContext"], Awaitable[RepeatOf | None]]


async def no_repeats(write: StagedWrite, ctx: "ToolContext") -> RepeatOf | None:
    """For tests of the tools alone; a chat turn always sets the real check."""
    return None


@dataclass
class TurnEntries:
    """Every coach's tool context in one message, so a cap counts all their entries."""

    contexts: list["ToolContext"] = field(default_factory=list)
    # Search results by normalised query, for the whole message (web_search's cache)
    found: dict[str, list[dict[str, str]]] = field(default_factory=dict)

    def count(self) -> int:
        return sum(len(c.staged_writes) for c in self.contexts)


@dataclass
class ToolContext:
    mode: Literal["guest", "account"]
    trace_id: str
    user_id: int | None = None
    sessions: async_sessionmaker[AsyncSession] | None = None  # account mode only
    gate_write: GateHook = allow_all
    find_repeat: RepeatHook = no_repeats
    search: Any = None  # WebSearch; typed loosely to avoid an import cycle
    search_keys: list[SpendKey] = field(default_factory=list)  # credit caps (Plan C.13)
    staged_writes: list[StagedWrite] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    searches_used: int = 0
    untrusted: bool = False  # a web search result entered the turn (Plan C.17)
    # Only the call answering the person's message may log; the agent sets "off" for a
    # retry or any other call of Holos's own (Plan C.17, Part E #65)
    writes: Literal["allowed", "off"] = "allowed"
    # What get_recent_logs read, as the gate's `had` (Part E #65): kept across a retry,
    # since the retry still sees the tool results
    read_logs: list[dict[str, Any]] = field(default_factory=list)
    # When the person said it and their time zone: a log's `when` is worked out from
    # these (Part E #51); None is the moment the tool runs
    said: datetime | None = None
    tz: ZoneInfo = UTC_ZONE
    # Shared by the coaches of one message (ENTRIES_PER_TURN); None: this context alone
    turn: TurnEntries | None = None
    # web_search's cache: the message's (turn's) if there is one, else this context's
    found: dict[str, list[dict[str, str]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.turn is not None:
            self.turn.contexts.append(self)
            self.found = self.turn.found

    def entries_in_turn(self) -> int:
        return self.turn.count() if self.turn is not None else len(self.staged_writes)


# Any: each handler takes its own args model, which Tool.run has validated
ToolHandler = Callable[[Any, ToolContext], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class Tool:
    name: str
    kind: Literal["read", "write", "search"]
    description: str
    args_model: type[BaseModel]
    handler: ToolHandler

    async def run(self, raw_args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        """Validate the model's arguments, then run. Bad arguments come back as an error
        the model can read, not an exception."""
        try:
            args = self.args_model.model_validate(raw_args)
        except ValidationError as exc:
            errors = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
            return {"status": "invalid_arguments", "errors": errors[:5]}
        return await self.handler(args, ctx)
