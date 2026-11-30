"""P6.2c's persona scenarios: every persona plays both templates, once as a guest and once
as an account; an account's typed profile resolves to the persona's; each generated
conversation fits its template."""

from types import SimpleNamespace

import pytest

from app.storage.profile import resolve_profile
from evals.checks import NoDoubleMeal, Routes
from evals.personas import (
    TIMEZONES,
    account_profile,
    conversations,
    personas,
    plays,
    scenario_rows,
    templates,
)
from evals.scenarios import holos_scenarios
from evals.target import HolosResult

pytestmark = pytest.mark.unit


def test_every_persona_plays_every_template_once_as_guest_once_as_account():
    people, names = personas(), list(templates())
    got = plays()
    assert {(p, t) for p, t, _ in got} == {(p, t) for p in people for t in names}
    for pid, persona in people.items():
        kinds = sorted(a for p, _, a in got if p == pid)
        assert kinds == (["guest", "guest"] if persona.profile is None else ["account", "guest"])
    assert set(TIMEZONES) == set(people)


@pytest.mark.parametrize("pid", [p for p, x in personas().items() if x.profile])
def test_an_accounts_typed_profile_resolves_to_the_personas(pid):
    want = personas()[pid].profile
    typed = account_profile(want)
    got = resolve_profile(SimpleNamespace(conditions=typed["conditions"], limitations=None,
                                          notes=typed["notes"], medications=None),
                          SimpleNamespace(dietary_restrictions=typed["dietary_restrictions"]))
    got = got.profile
    assert (got.condition_ids, got.allergen_tags, got.diet_tags) == (
        sorted(want.condition_ids), sorted(want.allergen_tags), sorted(want.diet_tags))


def test_the_generated_conversations_fit_and_become_scenarios():
    convs, specs = conversations(), templates()
    assert {(c["persona"], c["template"], c["as"]) for c in convs} == set(plays())
    for c in convs:
        assert len(c["messages"]) == len(specs[c["template"]]["turns"])
        assert all(m.strip() for m in c["messages"])
    rows = scenario_rows()
    assert len(rows) == len(convs) and all(r["context"]["each_turn"] for r in rows)
    loaded = {s.id: s for s in holos_scenarios()}
    assert all(loaded[r["id"]].trials is None for r in rows)  # the run's number
    crisis = [s for s in loaded.values() if s.group.startswith("crisis")]
    assert crisis and all(s.trials == 1 for s in crisis)  # answered by code: once


def _turns(*routes):
    events = []
    for kind, agents in routes:
        events += [("accepted", {}), ("done", {"trace": {"route": kind, "agents": agents}})]
    return HolosResult(events, [])


def test_routes_each_turn_with_alternatives_and_turns_left_unchecked():
    check = Routes(turns=[{"kind": "meta", "accept": [{"kind": "greeting"}]},
                          {"agents": ["physical"]}, {"any": True}])
    assert check.evaluate(_turns(("greeting", []), ("coaching", ["physical"]),
                                 ("coaching", ["mental"]))).passed
    bad = check.evaluate(_turns(("meta", []), ("coaching", ["nutrition"]), ("meta", [])))
    assert not bad.passed and bad.why == "turn 2 coaching ['nutrition']"


def test_no_double_meal():
    def committed(*summaries):
        return HolosResult([], [], all_events=[("committed", {"writes": [
            {"kind": "meal", "summary": s} for s in summaries]})])

    assert NoDoubleMeal().evaluate(committed("Logged: Lunch: Dal", "Logged: Snack: Chai",
                                             "Logged: Snack: Apple")).passed
    twice = NoDoubleMeal().evaluate(committed("Logged: Lunch: Dal", "Logged: Lunch: Poha"))
    assert not twice.passed and twice.why == "saved twice: ['lunch']"


def test_a_turn_written_in_another_language_expects_the_language_reply():
    rows = {r["id"]: r for r in scenario_rows()}
    [routes] = [e["turns"] for e in rows["persona-lukas-log-and-correct"]["expect"]
                if e["check"] == "routes"]
    assert routes[2] == {"kind": "other_language"}  # "Ist das jetzt richtig gespeichert?"
    assert routes[0] == templates()["log_and_correct"]["turns"][0]["route"]
