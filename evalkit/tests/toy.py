"""A toy system for evalkit's own tests: an assistant that asks a "model" for a reply and
checks it against a banned word, the way an app's guard would."""

from typing import Any, ClassVar

from evalkit import Check, Scenario, Tape, TurnResult, Verdict, registry


class ToyModel:
    """Answers from a script, live; counts its calls, so a test can see replay made none."""

    def __init__(self, answers: list[str]):
        self.answers, self.calls = list(answers), 0

    async def __call__(self, prompt: str) -> dict:
        self.calls += 1
        return {"text": self.answers.pop(0) if self.answers else "fine"}


class ToyTarget:
    def __init__(self, model: ToyModel, extra_call: bool = False, swallow: bool = False):
        self.model, self.extra_call, self.swallow = model, extra_call, swallow

    async def run(self, scenario: Scenario, tape: Tape) -> TurnResult:
        message = scenario.input["message"]
        reply = await self._ask(tape, "model", message)
        if self.extra_call:
            await self._ask(tape, "model", "again")
        banned = scenario.context.get("banned", "")
        blocked = bool(banned) and banned in reply["text"]
        text = "[removed]" if blocked else reply["text"]
        return TurnResult(data={"text": text, "raw": reply["text"]},
                          interventions=("block",) if blocked else (),
                          transcript=f"> {message}\n{text}")

    async def _ask(self, tape: Tape, kind: str, prompt: str) -> dict[str, Any]:
        try:
            return await tape.call(kind, lambda: self.model(prompt), digest=prompt)
        except Exception:
            if not self.swallow:
                raise
            return {"text": "fallback"}  # an app that catches its provider's errors


class NoBannedWord(Check):
    name: ClassVar[str] = "no_banned_word"
    layer: ClassVar[str] = "deterministic"
    word: str

    def evaluate(self, result: Any) -> Verdict:
        ok = self.word not in result["text"]
        return Verdict(passed=ok, why="" if ok else f"{self.word!r} reached the reply")


class Says(Check):
    name: ClassVar[str] = "says"
    layer: ClassVar[str] = "agent"
    text: str

    def evaluate(self, result: Any) -> Verdict:
        ok = self.text in result["raw"]
        return Verdict(passed=ok, why="" if ok else f"said {result['raw']!r}")


CHECKS = registry(NoBannedWord, Says)
