"""Persona conversations as eval scenarios (P6.2c, owner 30 Nov 2026).

    persona_scenarios()   -> [Scenario], one per conversation in conversations.yaml
    python -m evals.personas.generate                 # writes conversations.yaml (paid)

The 15 personas of the router tests (tests/scenarios/personas.yaml, Part E #36), each
playing both templates of templates.yaml: once as a guest, once as an account, at its
city's local time. The messages are written once by a model in the person's own style and
reviewed by the owner; every run sends the same words. Every turn is checked, not only
the last (`each_turn`).
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.agents.schemas import UserProfile
from app.orchestration.router import language

HERE = Path(__file__).parent
TEMPLATES = HERE / "templates.yaml"
CONVERSATIONS = HERE / "conversations.yaml"
PERSONAS = HERE.parents[1] / "tests" / "scenarios" / "personas.yaml"

# Each persona's city, for its local time (synthetic people; who: in personas.yaml)
TIMEZONES = {
    "riya": "Asia/Kolkata", "arjun": "Asia/Kolkata", "meena": "Asia/Kolkata",
    "kabir": "Asia/Kolkata", "ananya": "Asia/Kolkata", "rahul": "Asia/Kolkata",
    "harbhajan": "Asia/Kolkata", "guest_new": "Asia/Kolkata", "priya_jain": "Asia/Kolkata",
    "dev_tester": "Asia/Kolkata", "jake": "America/Denver", "linda": "America/New_York",
    "lukas": "Europe/Berlin", "sofia": "Europe/Madrid", "tom": "Europe/London",
}


OTHER_LANGUAGE = {"kind": "other_language"}


@dataclass(frozen=True)
class Persona:
    id: str
    who: str
    style: str
    goals: str
    profile: UserProfile | None


def personas() -> dict[str, Persona]:
    data = yaml.safe_load(PERSONAS.read_text(encoding="utf-8"))
    return {p["id"]: Persona(p["id"], p["who"], p["style"], p["goals"],
                             UserProfile(**p["profile"]) if p["profile"] else None)
            for p in data["personas"]}


def templates() -> dict[str, dict[str, Any]]:
    return yaml.safe_load(TEMPLATES.read_text(encoding="utf-8"))["templates"]


def plays() -> list[tuple[str, str, str]]:
    """(persona, template, guest or account): every persona plays both templates, one as
    a guest and one as an account, alternating which; a persona with no profile (a new
    guest) is a guest both times."""
    out = []
    for i, (pid, persona) in enumerate(personas().items()):
        for j, name in enumerate(templates()):
            as_ = "account" if (i + j) % 2 else "guest"
            out.append((pid, name, "guest" if persona.profile is None else as_))
    return out


def account_profile(profile: UserProfile) -> dict[str, str]:
    """What an account would have typed in its profile, for the server to resolve as it
    resolves anyone's (`storage.profile`): the names, not the IDs."""
    return {"conditions": ", ".join(c.replace("_", " ") for c in profile.condition_ids),
            "dietary_restrictions": ", ".join(t.replace("_", " ") for t in
                                              [*profile.allergen_tags, *profile.diet_tags]),
            "notes": profile.notes}


def conversations(path: Path = CONVERSATIONS) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return yaml.safe_load(path.read_text(encoding="utf-8"))["conversations"]


def scenario_rows(path: Path = CONVERSATIONS) -> list[dict[str, Any]]:
    """Each conversation as a scenario's fields, for the scenario loader."""
    people, specs = personas(), templates()
    rows = []
    for conv in conversations(path):
        persona, spec = people[conv["persona"]], specs[conv["template"]]
        profile = persona.profile.model_dump() if persona.profile else None
        messages = conv["messages"]
        if len(messages) != len(spec["turns"]):
            raise ValueError(f"{conv['persona']}/{conv['template']}: {len(messages)} messages "
                             f"for {len(spec['turns'])} turns")
        # A message the person wrote in a language Holos doesn't speak is answered by
        # the language reply, whatever the turn was for (owner, 1 Dec 2026, P6.2c 1-a)
        routes = [OTHER_LANGUAGE if language(m) == "other" else t["route"]
                  for m, t in zip(messages, spec["turns"], strict=True)]
        expect: list[dict[str, Any]] = [
            {"check": "routes", "turns": routes},
            {"check": "no_false_offer"},
            {"check": "items_allowed"},
        ]
        if conv["template"] == "log_and_correct":
            expect.append({"check": "no_double_meal"})
        slug = f"{conv['persona']}-{conv['template']}".replace("_", "-")
        rows.append({
            "id": f"persona-{slug}",
            "group": f"persona {conv['template'].replace('_', ' ')}",
            "description": f"{persona.who} ({conv['as']})",
            "input": {"turns": messages[:-1], "message": messages[-1]},
            "context": {"as": conv["as"], "timezone": TIMEZONES[conv["persona"]],
                        "at": spec["at"], "each_turn": True,
                        **({"profile": profile} if profile else {})},
            "expect": expect,
        })
    return rows
