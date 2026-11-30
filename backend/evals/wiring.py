"""Holos's model and search calls through an evalkit tape (P6.1, E086): live, the real call
is made and recorded; in replay, the recorded answer comes back and nothing is called.

A call's kind is its reply schema (router, physical, nutrition, mental, reader) or, for a
free-text call, its prompt (summary, logged_note); calls are matched by kind and order, so
coaches answering side by side can finish in any order. Its digest covers what Holos's own
code decides (the system prompt, the schema, the tools offered, the person's words), not
the per-turn note with the time in it, so a prompt changed since the recording shows in
the report.
"""

import hashlib
import json
from dataclasses import dataclass, field, replace
from typing import Any

from evalkit import RecordedFailure, Tape
from pydantic import BaseModel

from app.observability.tracer import CAUSES
from app.orchestration import logged_note
from app.orchestration.coordinator import SUMMARY_PROMPT
from app.providers import (
    BadRequest,
    LLMResult,
    ModelTurn,
    ProviderError,
    ProviderTimeout,
    ProviderUnavailable,
    RateLimited,
    ToolCall,
    Turn,
    Usage,
)
from app.providers.base import (
    AccountFailure,
    MalformedOutput,
    NoCapacity,
    OverBudget,
    ProviderStalled,
)

SCHEMA_KINDS = {"RouterReply": "router", "PhysicalReply": "physical",
                "NutritionReply": "nutrition", "MentalReply": "mental", "ReaderReply": "reader"}
TEXT_KINDS = {SUMMARY_PROMPT: "summary", logged_note.PROMPT: "logged_note"}
# A failure recorded live fails the same way in replay, so retries and fallbacks repeat
ERRORS: dict[str, type[ProviderError]] = {e.__name__: e for e in (
    RateLimited, ProviderUnavailable, ProviderTimeout, ProviderStalled, BadRequest,
    AccountFailure, NoCapacity, OverBudget, MalformedOutput)}


def _recorded(exc: RecordedFailure, provider: str) -> ProviderError:
    """The failure as Holos raised it live, by its recorded code. A call Holos cut off
    is played back as its deadline at once: replay never waits on a clock."""
    if exc.error_type == RecordedFailure.CANCELLED:
        return ProviderTimeout("deadline reached", provider, cause="deadline_waiting")
    error = ERRORS.get(exc.error_type, ProviderUnavailable)
    cause = exc.cause if exc.cause in CAUSES else None
    return error(exc.message, provider, cause=cause)


def call_kind(system: str | None, schema: type[BaseModel] | None) -> str:
    if schema is not None:
        return SCHEMA_KINDS.get(schema.__name__, schema.__name__.lower())
    return TEXT_KINDS.get(system or "", "text")


def digest(messages, system, schema, tools) -> str:
    said = [m.text for m in messages if isinstance(m, Turn) and m.role == "user"]
    material = json.dumps([system or "", schema.__name__ if schema else "",
                           sorted(t.name for t in tools or ()), said], ensure_ascii=False)
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def encode(result: LLMResult) -> dict[str, Any]:
    turn = result.turn
    return {
        "provider": result.provider, "model": result.model, "text": result.text,
        "parsed": result.parsed.model_dump(mode="json") if result.parsed is not None else None,
        "tool_calls": [[c.id, c.name, c.arguments] for c in result.tool_calls],
        "usage": [result.usage.tokens_in, result.usage.tokens_out,
                  result.usage.reasoning_tokens, result.usage.cached_tokens],
        "truncated": result.truncated, "request_id": result.request_id,
        "turn": None if turn is None else {
            "provider": turn.provider, "items": list(turn.items), "text": turn.text,
            "tool_calls": [[c.id, c.name, c.arguments] for c in turn.tool_calls]},
    }


def decode(data: dict[str, Any], schema: type[BaseModel] | None) -> LLMResult:
    calls = tuple(ToolCall(*c) for c in data["tool_calls"])
    turn = data["turn"]
    parsed = data["parsed"]
    return LLMResult(
        provider=data["provider"], model=data["model"], text=data["text"],
        parsed=schema.model_validate(parsed) if parsed is not None and schema else None,
        tool_calls=calls, usage=Usage(*data["usage"]), truncated=data["truncated"],
        request_id=data["request_id"],
        turn=None if turn is None else ModelTurn(
            provider=turn["provider"], items=tuple(turn["items"]), text=turn["text"],
            tool_calls=tuple(ToolCall(*c) for c in turn["tool_calls"])))


@dataclass
class Seen:
    """A model call as the coaches made it: what Holos asked and what came back."""

    kind: str
    tool_calls: list[tuple[str, dict]]
    sent: str = ""  # the text of every turn Holos sent the model, joined


@dataclass
class TapeProvider:
    """The chat's provider for one trial: `inner` is the real provider when recording, None
    in replay. Named as the real one, so breakers and scheduler slots are the same."""

    inner: Any
    tape: Tape
    name: str = "openai"
    seen: list[Seen] = field(default_factory=list)

    @property
    def streams(self) -> bool:
        return bool(getattr(self.inner, "streams", False))

    async def generate(self, messages, *, options, system=None, tools=None, schema=None,
                       progress=None, opened=None) -> LLMResult:
        kind = call_kind(system, schema)

        async def live() -> dict[str, Any]:
            if self.inner is None:
                raise RuntimeError("a live call in replay: the tape should have answered")
            return encode(await self.inner.generate(
                messages, options=options, system=system, tools=tools, schema=schema,
                progress=progress, opened=opened))

        try:
            data = await self.tape.call(kind, live, digest(messages, system, schema, tools))
        except RecordedFailure as exc:
            raise _recorded(exc, self.name) from None
        result = decode(data, schema)
        sent = "\n".join(m.text for m in messages if isinstance(m, Turn) and m.text)
        self.seen.append(Seen(kind, [(c.name, c.arguments) for c in result.tool_calls],
                              f"{system or ''}\n{sent}"))
        if result.turn is None:  # a provider's turn is echoed back before tool results
            result = replace(result, turn=ModelTurn(provider=result.provider, items=(),
                                                    tool_calls=result.tool_calls,
                                                    text=result.text))
        return result


@dataclass
class TapeSearch:
    """Tavily's `search` for one trial: `inner` is the real client when recording."""

    inner: Any
    tape: Tape

    async def search(self, query: str, **kwargs) -> dict[str, Any]:
        async def live() -> dict[str, Any]:
            if self.inner is None:
                raise RuntimeError("a live search in replay: the tape should have answered")
            return await self.inner.search(query, **kwargs)

        key = hashlib.sha256(query.encode()).hexdigest()[:16]
        return await self.tape.call("search", live, key)

