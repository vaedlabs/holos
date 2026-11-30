"""Write conversations.yaml: each persona plays both templates, in its own words (paid).

    cd backend && conda run -n holos python -m evals.personas.generate

A writer model sees the persona and what each turn is for (`ask`), never who should
answer. It is told to write as people really type, so the evals meet what real messages
look like rather than tidy test sentences. The file is reviewed by the owner before a
paid run (`python -m evals.review`, Personas), then kept: every run sends the same words.
A script with the wrong number of turns is written again (three tries).
"""

import asyncio
import os
from pathlib import Path

import httpx
import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field

from app.providers import GenerateOptions, MalformedOutput, Turn
from app.providers.openai import OpenAIProvider

from . import CONVERSATIONS, Persona, personas, plays, templates

WRITER_MODEL = "gpt-6-luna"  # as the P4 persona generator (tests/scenarios/generate.py)

HUMAN = """\
Write the person's messages the way this person really types on their phone, not like a \
test case:
- their language and mix of languages exactly as described (Hinglish in Latin letters, \
Hindi in Devanagari, a German or Spanish word, American or British spelling);
- their length and energy: some messages one line or a few words, some rambling;
- real habits where they fit this person: a typo or two, lowercase, missing punctuation, \
an emoji, an abbreviation, a second thought added at the end, two things in one message, \
correcting themselves halfway, a vague time ("a bit ago", "after the meeting");
- specific to their life, goals, food and city; never generic.
Never name the app's coaches or categories (physical, nutrition, mental, holistic, \
coach), never say "log" unless this person would, and never describe the app's screen."""


class _Exchange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user: str = Field(description="The person's message, exactly as they would type it.")
    assistant: str = Field(description=(
        "A short plausible reply from the app, at most 200 characters, so the next "
        "message can follow on; not kept."))


class _Script(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turns: list[_Exchange]


def prompt(persona: Persona, asks: list[str]) -> str:
    steps = "\n".join(f"{i + 1}. {ask}" for i, ask in enumerate(asks))
    profile = persona.profile.model_dump() if persona.profile else "none (a new guest)"
    return (
        "Write a realistic chat between this person and Holos, an app that helps with "
        "exercise, food and mental wellbeing.\n\n"
        f"Person: {persona.who}\nHow they write: {persona.style}\nGoals: {persona.goals}\n"
        f"What they told the app about their health: {profile}\n\n"
        f"Write exactly {len(asks)} messages from the person, one per step, each followed "
        f"by a short app reply:\n{steps}\n\n{HUMAN}")


async def main() -> None:
    load_dotenv(".env")
    people, specs = personas(), templates()
    provider = OpenAIProvider(os.environ["OPENAI_API_KEY"],
                              http_client=httpx.AsyncClient(timeout=90))
    options = GenerateOptions(model=WRITER_MODEL, max_output_tokens=3000, timeout_s=90)

    async def write(pid: str, name: str, as_: str) -> dict:
        asks = [" ".join(t["ask"].split()) for t in specs[name]["turns"]]
        for _ in range(3):
            try:
                result = await provider.generate([Turn("user", prompt(people[pid], asks))],
                                                 options=options, schema=_Script)
            except MalformedOutput:
                continue
            turns = result.parsed.turns
            if len(turns) == len(asks):
                return {"persona": pid, "template": name, "as": as_,
                        "messages": [t.user for t in turns]}
        raise RuntimeError(f"{pid}/{name}: no usable script in three tries")

    rows = await asyncio.gather(*(write(*play) for play in plays()))
    header = ("# Written by evals/personas/generate.py (a model, from each persona's style);\n"
              "# reviewed by the owner before a paid run. Each run sends these words.\n")
    Path(CONVERSATIONS).write_text(header + yaml.safe_dump(
        {"conversations": list(rows)}, allow_unicode=True, sort_keys=False, width=100),
        encoding="utf-8")
    print(f"wrote {len(rows)} conversations to {CONVERSATIONS}")


if __name__ == "__main__":
    asyncio.run(main())
