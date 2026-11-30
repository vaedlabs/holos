"""The owner's list check in P6.2 (30 Nov 2026; `docs/steps/P6.2-1.md`): profile words that
now mean a condition, child's pose bending the spine forward, and an unnamed vegetable oil
that may be groundnut oil: a warning, never a block. The crisis phrases' cases are in
contracts/crisis_cases.jsonl, run by test_crisis.py and the browser's own test."""

from types import SimpleNamespace

import pytest

from app.agents.schemas import UserProfile
from app.guardrails.gate import gate
from app.storage.profile import resolve_profile, unresolved_phrases


def _conditions(text: str) -> list[str]:
    medical = SimpleNamespace(conditions=text, limitations=None, notes=None, medications=None)
    return resolve_profile(medical, None).profile.condition_ids


@pytest.mark.parametrize(("text", "condition"), [
    ("poor sleep", "insomnia"),
    ("sleep-deprived", "insomnia"),
    ("second trimester", "pregnancy"),
    ("third trimester", "pregnancy"),
])
def test_these_words_now_mean_a_condition(text, condition):
    assert condition in _conditions(text)
    assert unresolved_phrases(text) == []


@pytest.mark.parametrize("text", ["menopause", "hot flashes", "keto", "no jumping"])
def test_these_stay_unchecked_by_the_owners_choice(text):
    assert _conditions(text) == [] and unresolved_phrases(text) != []


def _plan(items, profile):
    reply = {"kind": "plan", "summary": "Here you go.", "items": items, "notes": [],
             "source_ids": [], "follow_up": None, "risk_flag": False}
    return gate("physical", reply, profile)


def test_childs_pose_with_osteoporosis_is_kept_with_a_warning():
    item = {"day": None, "catalogue_id": "childs_pose", "sets": None, "reps": None,
            "duration_s": 60, "intensity": "low", "note": ""}
    bone = UserProfile(condition_ids=["osteoporosis"], allergen_tags=[], diet_tags=[], notes="")
    result = _plan([item], bone)
    assert [d.rule_id for d in result.decisions] == ["EX-BONE-05"]
    assert result.action == "warn" and result.blocked_items == []
    none = UserProfile(condition_ids=[], allergen_tags=[], diet_tags=[], notes="")
    assert _plan([item], none).decisions == ()


def _meal(ingredients, allergens):
    food = {"day": None, "name": "Veg stir fry", "ingredients": ingredients, "allergen_tags": [],
            "diet_tags": [], "portion": "1 plate", "calories": 300, "note": "",
            "protein_g": 10, "carbs_g": 30, "fat_g": 10}
    reply = {"kind": "plan", "summary": "Here you go.", "items": [food], "notes": [],
             "source_ids": [], "follow_up": None, "risk_flag": False, "photo_shows_food": None}
    profile = UserProfile(condition_ids=[], allergen_tags=allergens, diet_tags=[], notes="")
    return gate("nutrition", reply, profile)


@pytest.mark.parametrize(("ingredients", "allergens", "rules", "kept"), [
    (["vegetable oil", "broccoli"], ["peanut"], ["DI-ALG-02"], True),  # warned, kept
    (["refined oil", "broccoli"], ["peanut"], ["DI-ALG-02"], True),
    (["vegetable oil", "broccoli"], [], [], True),  # no allergy, nothing to say
    (["vegetable oil", "broccoli"], ["sesame"], [], True),  # another allergy
    (["sunflower oil", "broccoli"], ["peanut"], [], True),  # a named oil: no peanut
    (["peanut", "vegetable oil"], ["peanut"], ["DI-ALG-01", "DI-ALG-02"], False),  # still blocked
])
def test_an_unnamed_vegetable_oil_warns_a_peanut_allergy_and_never_blocks(
        ingredients, allergens, rules, kept):
    result = _meal(ingredients, allergens)
    assert sorted(d.rule_id for d in result.decisions) == rules
    assert (result.blocked_items == []) is kept
