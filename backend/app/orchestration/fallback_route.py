"""Who answers when the router's model can't: Holos's own rules, no model (R20).

    decision = rules_route(message, history)   # RouteDecision(..., by="rules")

Read only after the router failed with a code that says its model is slow, down for now or
answered unusably (`coordinator._route`). The words and the fixed replies are data,
reviewed by the owner (`routing_rules.yaml`, which says how a message is read); how well
they route is measured against every eval message (D089). Deterministic: the same message
and history route the same way.
"""

import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from app.agents.schemas import AgentName, HistoryTurn
from app.orchestration.router import (
    AGENT_ORDER,
    OTHER_LANGUAGE_FALLBACK,
    RouteDecision,
    language,
)

RULES = Path(__file__).with_name("routing_rules.yaml")


@lru_cache(maxsize=1)
def _rules() -> dict[str, Any]:
    data = yaml.safe_load(RULES.read_text(encoding="utf-8"))
    if set(data["coaches"]) != set(AGENT_ORDER):
        raise ValueError(f"routing_rules.yaml names {sorted(data['coaches'])}, not the coaches")
    def words(items: list[str]) -> list[str]:
        return [_text(w) for w in items]

    return {
        "coaches": {c: (words(d["words"]), words(d.get("weak", [])))
                    for c, d in data["coaches"].items()},
        "after": (words(data["context"]["after"]["markers"]), data["context"]["after"]["words"]),
        "before": (words(data["context"]["before"]["markers"]),
                   data["context"]["before"]["words"]),
        "greeting": sorted(words(data["greeting"]), key=len, reverse=True),
        **{name: words(data[name]) for name in ("bare", "closers", "asks", "follow_up",
                                                "off_topic", "about")},
        "replies": data["replies"],
    }


def _text(text: str) -> str:
    """Lowercased words, one space apart: punctuation and symbols are spaces."""
    kept = "".join(" " if unicodedata.category(c)[0] in "PSZC" and c != "-" else c
                   for c in unicodedata.normalize("NFC", text.lower()))
    return " ".join(kept.split())


def _has(text: str, phrase: str) -> bool:
    return f" {phrase} " in f" {text} "


def _without_context(text: str) -> str:
    """The message without the words that only say when: the two after "after" or
    "before", the one before "के बाद" or "ke baad"."""
    words = text.split()
    drop: set[int] = set()
    for markers, span, ahead in (_rules()["after"] + (True,), _rules()["before"] + (False,)):
        for marker in markers:
            size = len(marker.split())
            for i in range(len(words) - size + 1):
                if words[i:i + size] == marker.split():
                    taken = (range(i, min(i + size + span, len(words))) if ahead
                             else range(max(i - span, 0), i + size))
                    drop.update(taken)
    return " ".join(w for i, w in enumerate(words) if i not in drop)


def _reply(kind: str, message: str) -> str:
    replies = _rules()["replies"][kind]
    reply: str = replies["hindi"] if language(message) == "hindi" else replies["english"]
    return reply


def rules_route(message: str, history: list[HistoryTurn] | None = None) -> RouteDecision:
    """In the order `routing_rules.yaml` gives."""
    if language(message) == "other":  # as the router: never to a coach
        return RouteDecision("other_language", reply=OTHER_LANGUAGE_FALLBACK, by="rules")
    rules, whole = _rules(), _text(message)
    asks = "?" in message or any(_has(whole, w) for w in rules["asks"])
    rest = whole
    for phrase in [*rules["greeting"], *rules["bare"]]:
        rest = f" {rest} ".replace(f" {phrase} ", " ").strip()
    # A hello opens the message ("hi" inside one is also Hindi's "only"); a goodbye or
    # thanks can come anywhere
    hello = (any(f"{whole} ".startswith(f"{w} ") for w in rules["greeting"])
             or any(_has(whole, w) for w in rules["closers"]))
    if whole and (not rest or (hello and not asks)):
        return RouteDecision("greeting", reply=_reply("greeting", message), by="rules")
    text = _without_context(whole)
    last = next((t for t in reversed(history or []) if t.role == "assistant"), None)
    follows = _follow(last.agents) if last is not None and last.agents else ()
    if agents := _coaches(text, strength=0):
        return RouteDecision("coaching", agents, by="rules")
    if follows and any(_has(whole, w) for w in rules["follow_up"]):
        return RouteDecision("coaching", follows, by="rules")
    if agents := _coaches(text, strength=1):
        return RouteDecision("coaching", agents, by="rules")
    if any(_has(whole, p) for p in rules["about"]):
        return RouteDecision("meta", reply=_reply("about", message), by="rules")
    if any(_has(whole, p) for p in rules["off_topic"]):
        return RouteDecision("off_topic", reply=_reply("off_topic", message), by="rules")
    if follows:  # anything else after a coach's answer follows it
        return RouteDecision("coaching", follows, by="rules")
    return RouteDecision("unclear", reply=_reply("unclear", message), by="rules")


def _coaches(text: str, strength: int) -> tuple[AgentName, ...]:
    """The coaches whose words (strength 0) or weak words (1) are in the text."""
    return tuple(a for a in AGENT_ORDER
                 if any(_has(text, w) for w in _rules()["coaches"][a][strength]))


def _follow(agents: list[AgentName]) -> tuple[AgentName, ...]:
    return tuple(a for a in AGENT_ORDER if a in agents)
