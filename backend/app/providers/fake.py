"""FakeProvider: scripted results for tests and LLM_MODE=fake (Plan C.9). No network."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from .base import (
    GenerateOptions,
    LLMResult,
    Message,
    ModelTurn,
    Opened,
    Progress,
    ProviderName,
    ToolSpec,
)


@dataclass(frozen=True)
class Slow:
    """A step that takes `seconds` before it happens (a slow call)."""

    seconds: float
    step: "Step"


@dataclass(frozen=True)
class Stream:
    """A streamed step: `silent` sleeps before the response headers (reported to `opened`
    after it, with the provider's request_id); then for each gap, sleep it and report one
    event; then the step happens. output=False: the events only say the stream is alive
    (no reply text)."""

    gaps: tuple[float, ...]
    step: "Step"
    silent: float = 0.0
    output: bool = True


@dataclass(frozen=True)
class Held:
    """A step that waits until the test sets `go` (a call that hangs until let go). It
    sets `started` as it begins and `ended` as its wait ends, let go or cancelled, so a
    test waits for those and not for a while."""

    step: "Step"
    started: asyncio.Event = field(default_factory=asyncio.Event)
    go: asyncio.Event = field(default_factory=asyncio.Event)
    ended: asyncio.Event = field(default_factory=asyncio.Event)


# A script step: a result, an exception to raise, a function of the call, a slow, streamed
# or held step
Step = LLMResult | Exception | Callable[["FakeCall"], LLMResult] | Slow | Stream | Held


@dataclass(frozen=True)
class FakeCall:
    messages: list[Message]
    options: GenerateOptions
    system: str | None
    tools: list[ToolSpec] | None
    schema: type[BaseModel] | None


@dataclass
class FakeProvider:
    script: list[Step] = field(default_factory=list)
    delay_s: float = 0.0
    name: ProviderName = "fake"
    streams: bool = False  # True: the ResilientProvider applies its silence rules
    request_id: str | None = None  # reported to `opened` when a call starts
    calls: list[FakeCall] = field(default_factory=list)
    # Answers every call instead of the script, for a server that runs for hours
    # (LLM_MODE=fake); its calls aren't kept, which would grow without end
    respond: Callable[[FakeCall], "Step"] | None = None

    async def generate(
        self,
        messages: list[Message],
        *,
        options: GenerateOptions,
        system: str | None = None,
        tools: list[ToolSpec] | None = None,
        schema: type[BaseModel] | None = None,
        progress: Progress | None = None,
        opened: Opened | None = None,
    ) -> LLMResult:
        call = FakeCall(list(messages), options, system, tools, schema)
        if self.respond is None:
            self.calls.append(call)

        def headers() -> None:
            if opened is not None and self.request_id is not None:
                opened(self.request_id)

        if self.respond is not None:
            step = self.respond(call)
        elif not self.script:
            raise AssertionError(f"FakeProvider {self.name!r} has no scripted step left")
        else:
            step = self.script.pop(0)
        if not isinstance(step, Stream):
            headers()
        if self.delay_s:
            await asyncio.sleep(self.delay_s)  # clock: fake_delays
        # ends: a count: the steps nest a finite depth
        while isinstance(step, Slow | Stream | Held):
            if isinstance(step, Held):
                step.started.set()
                try:
                    await step.go.wait()
                finally:
                    step.ended.set()
            elif isinstance(step, Slow):
                await asyncio.sleep(step.seconds)  # clock: fake_delays
            else:
                await asyncio.sleep(step.silent)  # clock: fake_delays
                headers()
                for gap in step.gaps:
                    await asyncio.sleep(gap)  # clock: fake_delays
                    if progress is not None:
                        progress(step.output)
            step = step.step
        if isinstance(step, Exception):
            raise step
        result = step(call) if callable(step) else step
        if result.turn is None:  # fill the turn so callers can echo it like a real provider
            result = _with_turn(result)
        return result


def _with_turn(result: LLMResult) -> LLMResult:
    from dataclasses import replace

    return replace(result, turn=ModelTurn(provider=result.provider, items=(),
                                          tool_calls=result.tool_calls, text=result.text))


def reply(parsed: BaseModel, tokens: tuple[int, int] = (100, 50), **kw: Any) -> LLMResult:
    """A scripted final reply."""
    from .base import Usage

    return LLMResult(provider="fake", model=kw.pop("model", "fake-model"), parsed=parsed,
                     text=parsed.model_dump_json(), usage=Usage(*tokens), **kw)
