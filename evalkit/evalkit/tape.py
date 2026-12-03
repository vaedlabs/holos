"""Recording and replay of the calls a system makes to things that don't answer the same way
twice: models, web search.

The target routes each such call through a tape: `await tape.call(kind, live)`. Live, the
`Recorder` makes the call (`live()`, returning JSON-able data) and keeps the answer; in
replay, the `Replayer` hands back the recorded answer and never calls out.

Calls are matched by kind and by what they ask (the target's digest of the request), and
among identical requests by the order they started ("router" 1, "physical" 1…), never by
when they finished: calls that run side by side may start and finish in any order. A
replay that asks for a call the recording doesn't have, or leaves recorded calls unused,
is out of date: `Stale`, reported apart from pass and fail.

A call that failed is recorded with its error and its cause code, and fails the same way in
replay. A call the system cut off (its deadline, or a backup that answered first) is
recorded as `cancelled`: replay plays it back by that code at once, never by waiting, so a
trial replays the same whatever the clock did when it was recorded.
"""

import asyncio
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

    CANCELLED = "Cancelled"  # cut off by the system, not failed by the call

    def __init__(self, kind: str, error_type: str, message: str, cause: str | None = None):
        super().__init__(f"{kind}: {error_type}: {message}")
        self.kind, self.error_type, self.message = kind, error_type, message
        self.cause = cause


class Recorder:
    mode: Mode = "live"

    def __init__(self) -> None:
        self.entries: list[JSON] = []
        self._seen: defaultdict[str, int] = defaultdict(int)
        self._ended: defaultdict[str, int] = defaultdict(int)
        self.problem: str | None = None  # a recorder has none; the runner reads both alike

    async def call(self, kind: str, live: Callable[[], Awaitable[JSON]], digest: str = "") -> JSON:
        self._seen[kind] += 1
        # `group`: how many calls of this kind had ended when this one started; calls
        # that share it ran side by side (a backup racing the first call)
        entry: JSON = {"kind": kind, "n": self._seen[kind], "group": self._ended[kind],
                       "digest": digest}
        try:
            result = await live()
        except asyncio.CancelledError:
            entry["error"] = {"type": RecordedFailure.CANCELLED, "message": "cut off"}
            raise
        except Exception as exc:
            entry["error"] = {"type": type(exc).__name__, "message": str(exc)[:500],
                              "cause": getattr(exc, "cause", None)}
            raise
        else:
            entry["result"] = result
            return result
        finally:
            self._ended[kind] += 1
            self.entries.append(entry)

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
        # In the order each call started (`n`): a call cut off is written when it ends
        for entry in sorted(entries, key=lambda e: e.get("n", 0)):
            self._queues[entry["kind"]].append(entry)
        self._seen: defaultdict[str, int] = defaultdict(int)
        self._answered: set[tuple[str, int]] = set()  # (kind, group) that got an answer
        self.problem: str | None = None  # the first mismatch; the app may swallow the raise
        self.raised = False  # a call the recording didn't have: Stale was raised
        self.changed: list[str] = []  # calls whose request differs from the recorded one

    @classmethod
    def load(cls, path: Path) -> "Replayer":
        lines = path.read_text(encoding="utf-8").splitlines()
        return cls([json.loads(line) for line in lines if line.strip()])

    async def call(self, kind: str, live: Callable[[], Awaitable[JSON]], digest: str = "") -> JSON:
        self._seen[kind] += 1
        queue = self._queues[kind]
        for lost in [e for e in queue if _cut_off(e) and (kind, _group(e)) in self._answered]:
            queue.remove(lost)  # a backup that lost its race: replay answered without it
        if not queue:
            self._stale(f"call {kind} #{self._seen[kind]} isn't in the recording")
        # The recorded call that asked the same thing: calls of one kind that run side by
        # side start in whatever order the work before them finishes. In order only among
        # identical requests, or when the request has changed since (noted)
        entry = next((e for e in queue if digest and e.get("digest") == digest), queue[0])
        queue.remove(entry)
        if digest and entry.get("digest") and digest != entry["digest"]:
            self.changed.append(f"{kind} #{self._seen[kind]}")
        if "error" in entry:
            error = entry["error"]
            raise RecordedFailure(kind, error["type"], error["message"], error.get("cause"))
        self._answered.add((kind, _group(entry)))
        return entry["result"]

    def finish(self) -> None:
        # A call cut off and never asked for in replay lost a race: not a mismatch
        left = [f"{kind} x{n}" for kind, q in sorted(self._queues.items())
                if (n := sum(not _cut_off(e) for e in q))]
        if left and self.problem is None:
            self.problem = f"recorded calls not made: {', '.join(left)}"

    def _stale(self, message: str) -> None:
        if self.problem is None:
            self.problem = message
        self.raised = True
        raise Stale(message)


def _cut_off(entry: JSON) -> bool:
    return entry.get("error", {}).get("type") == RecordedFailure.CANCELLED


def _group(entry: JSON) -> int:
    # Recorded before groups: each call its own
    return entry.get("group", -entry.get("n", 0))


Tape = Recorder | Replayer
