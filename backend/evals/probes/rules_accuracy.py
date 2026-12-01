"""How well Holos's fallback rules route (R20, free), on two sets:

* tuned: what every eval expects (each scenario's `route` check, each persona turn's
  `routes` spec). The rules' words were chosen looking at these, so it flatters them.
* the router's tests: its own test conversations (tests/scenarios, Part E #36: 90
  conversations written by a model in 15 personas' styles, labelled by template). Unseen
  for the first rules (62%); their misses then shaped the rules' structure, so no longer
  held out.
* blind: 45 more conversations from the same generator and templates, written after the
  rules were settled (rules_blind.jsonl, 1 Dec 2026) and never used to change them: the
  honest number. Photo turns and coaches picked in the app are left out everywhere: code
  routes those before the router.

    cd backend && PYTHONPATH=../evalkit conda run -n holos python -m evals.probes.rules_accuracy
"""

from datetime import UTC, datetime
from pathlib import Path

from app.agents.schemas import HistoryTurn
from app.orchestration.fallback_route import rules_route
from evals.checks import Route, Routes, RouteSpec
from evals.scenarios import holos_scenarios
from tests.scenarios.scenarios import GENERATED, HERE, conversations

BLIND = HERE / "conversations_blind.jsonl"  # written apart from the router prompt (Part E #36)

NOW = datetime.now(UTC)


def cases() -> list[tuple[str, str, list[HistoryTurn], RouteSpec]]:
    """(scenario, message, history before it, what is expected)."""
    out = []
    for s in holos_scenarios():
        said = [*s.input.get("turns", []), s.input["message"]]
        for check in s.expect:
            if isinstance(check, Route):
                spec = RouteSpec(kind=check.kind, agents=check.agents)
                out.append((s.id, said[-1], [], spec))
            elif isinstance(check, Routes):
                history: list[HistoryTurn] = []
                for text, turn in zip(said, check.turns, strict=True):
                    if not turn.any:
                        out.append((s.id, text, list(history), turn))
                    # As if the model had routed the earlier turns as expected
                    history += [HistoryTurn(role="user", content=text, ts=NOW),
                                HistoryTurn(role="assistant", content="…", ts=NOW,
                                            agents=turn.agents or None)]
    return out


FRESH = Path(__file__).with_name("rules_blind.jsonl")


def held_out(paths: tuple[Path, ...]) -> tuple[int, list[str]]:
    total, misses = 0, []
    for path in paths:
        for convo in conversations(path):
            for i, turn in enumerate(convo.turns):
                if turn.spec.image or turn.spec.app_agents:
                    continue
                total += 1
                got = rules_route(turn.user, convo.history_before(i))
                if not convo.right(i, got.kind, got.agents):
                    misses.append(f"{convo.persona.id}/{convo.template}/{i}: {got.kind} "
                                  f"{list(got.agents)} (expected {turn.spec.kind} "
                                  f"{list(turn.spec.agents)}) ← {turn.user[:90]!r}")
    return total, misses


def main() -> None:
    rows = cases()
    misses = []
    for sid, text, history, spec in rows:
        got = rules_route(text, history)
        if not spec.allows(got.kind, list(got.agents)):
            misses.append(f"{sid}: {got.kind} {list(got.agents)} (expected {spec.kind} "
                          f"{spec.agents}) ← {text[:90]!r}")
    print(f"tuned: {len(rows) - len(misses)} of {len(rows)} as expected "
          f"({(len(rows) - len(misses)) / len(rows):.0%})")
    print("\n".join(misses))
    for name, paths in (("router's tests", (GENERATED, BLIND)), ("blind", (FRESH,))):
        total, missed = held_out(paths)
        print(f"\n{name}: {total - len(missed)} of {total} as expected "
              f"({(total - len(missed)) / total:.0%})")
        if name != "blind":  # the blind set's misses aren't read: it stays blind
            print("\n".join(missed))


if __name__ == "__main__":
    main()
