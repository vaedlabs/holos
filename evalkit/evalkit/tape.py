"""Recording and replay of the calls a system makes to things that don't answer the same way
twice: models, web search.

The target routes each such call through a tape: `await tape.call(kind, live)`. Live, the
`Recorder` makes the call (`live()`, returning JSON-able data) and keeps the answer; in
replay, the `Replayer` hands back the recorded answer and never calls out.

Calls are matched by kind and by their order within that kind ("router" 1, "physical" 1,
"physical" 2…), not by their order overall, so calls that run side by side may finish in
any order. A replay that asks for a call the recording doesn't have, or leaves recorded
calls unused, is out of date: `Stale`, reported apart from pass and fail.
"""

import json
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

Mode = Literal["live", "replay"]
JSON = dict[str, Any]


class Stale(Exception):
    """The recording no longer fits the code: record again."""


class RecordedFailure(Exception):
    """A call that failed when it was recorded, failing the same way in replay."""

    def __init__(self, kind: str, error_type: str, message: str):
        super().__init__(f"{kind}: {error_type}: {message}")
        self.kind, self.error_type, self.message = kind, error_type, message


class Recorder:
    mode: Mode = "live"

    def __init__(self) -> None:
        self.entries: list[JSON] = []
        self._seen: defaultdict[str, int] = defaultdict(int)
        self.problem: str | None = None  # a recorder has none; the runner reads both alike

    async def call(self, kind: str, live: Callable[[], Awaitable[JSON]], digest: str = "") -> JSON:
        self._seen[kind] += 1
        entry: JSON = {"kind": kind, "n": self._seen[kind], "digest": digest}
        try:
            result = await live()
        except Exception as exc:
            entry["error"] = {"type": type(exc).__name__, "message": str(exc)[:500]}
            self.entries.append(entry)
            raise
        entry["result"] = result
        self.entries.append(entry)
        return result

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # As recorded, keys in their order: a replay gives back exactly what came
        lines = [json.dumps(e, ensure_ascii=False) for e in self.entries]
        path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")

    def finish(self) -> None:
        pass


class Replayer:
    mode: Mode = "replay"

    def __init__(self, entries: list[JSON]):
        self._queues: defaultdict[str, deque[JSON]] = defaultdict(deque)
        for entry in entries:
            self._queues[entry["kind"]].append(entry)
        self._seen: defaultdict[str, int] = defaultdict(int)
        self.problem: str | None = None  # the first mismatch; the app may swallow the raise
        self.changed: list[str] = []  # calls whose request differs from the recorded one

    @classmethod
    def load(cls, path: Path) -> "Replayer":
        lines = path.read_text(encoding="utf-8").splitlines()
        return cls([json.loads(line) for line in lines if line.strip()])

    async def call(self, kind: str, live: Callable[[], Awaitable[JSON]], digest: str = "") -> JSON:
        self._seen[kind] += 1
        queue = self._queues[kind]
        if not queue:
            self._stale(f"call {kind} #{self._seen[kind]} isn't in the recording")
        entry = queue.popleft()
        if digest and entry.get("digest") and digest != entry["digest"]:
            self.changed.append(f"{kind} #{self._seen[kind]}")
        if "error" in entry:
            raise RecordedFailure(kind, entry["error"]["type"], entry["error"]["message"])
        return entry["result"]

    def finish(self) -> None:
        left = [f"{kind} x{len(q)}" for kind, q in sorted(self._queues.items()) if q]
        if left and self.problem is None:
            self.problem = f"recorded calls not made: {', '.join(left)}"

    def _stale(self, message: str) -> None:
        if self.problem is None:
            self.problem = message
        raise Stale(message)


Tape = Recorder | Replayer
