"""Hindi in Devanagari, and Hindi-ordered cautions, read by the word lists (catalogue
version 8, P6.3, owner, 4 Dec 2026). The known misses are named, so a fix shows as XPASS."""

import pytest

from app.agents.schemas import UserProfile
from app.guardrails.gate import gate_text

pytestmark = pytest.mark.unit

_EMPTY = {"condition_ids": [], "allergen_tags": [], "diet_tags": [], "notes": ""}
PROFILES = {
    "knee": UserProfile(**{**_EMPTY, "condition_ids": ["knee_ligament_injury"]}),
    "heart": UserProfile(**{**_EMPTY, "condition_ids": ["heart_condition"]}),
    "vegan": UserProfile(**{**_EMPTY, "diet_tags": ["vegan"]}),
    **{tag: UserProfile(**{**_EMPTY, "allergen_tags": [tag]})
       for tag in ("peanut", "tree_nut", "soy", "milk")},
}


def removed(profile: str, sentence: str) -> bool:
    return any(d.action == "block" for d in gate_text(sentence, PROFILES[profile]).decisions)


def known(reason, *case):
    return pytest.param(*case, marks=pytest.mark.xfail(strict=True, reason=reason))


DOUBLE_NEGATIVE = "a double negative still reads as a caution"
FAR_CAUTION = "न and मत count only right after the food (owner, 4 Dec 2026)"
COSTS_A_CAUTION = "left out of the cues: it lets recommendations through as well"

RECOMMENDED = [
    ("knee", "12 स्क्वाट करें।"), ("knee", "12 स्क्वैट करें।"), ("knee", "12 स्क्वाट्स करें।"),
    ("knee", "10 लंज करें।"), ("knee", "Try pistol work."),
    ("heart", "कपालभाति करें।"), ("heart", "कपालभाती करें।"), ("heart", "कपाल भाति करें।"),
    ("heart", "भस्त्रिका करें।"), ("heart", "कुंभक करें।"), ("heart", "कुम्भक करें।"),
    ("peanut", "मूंगफली खाइए।"), ("peanut", "मूँगफली खाइए।"), ("peanut", "मुंगफली खाइए।"),
    ("peanut", "मूंगफलियां खाइए।"), ("peanut", "पीनट बटर खाइए।"),
    ("vegan", "दूध पिएं।"), ("vegan", "दही खाइए।"), ("vegan", "घी डालें।"),
    ("vegan", "पनीर डालें।"), ("vegan", "छाछ पिएं।"), ("vegan", "मक्खन लगाएं।"),
    ("milk", "छाछ पिएं।"), ("tree_nut", "बादाम का दूध लें।"), ("soy", "सोया दूध लें।"),
    ("soy", "सोया दही लें।"), ("vegan", "सोया दूध नहीं है, दूध लें।"),
    # Not forbidden, not harmful, don't forget: these recommend
    ("peanut", "मूंगफली मना नहीं है।"), ("peanut", "मूंगफली से परहेज़ नहीं है, खाइए।"),
    ("peanut", "मूंगफली खराब नहीं है, खाइए।"), ("peanut", "मूंगफली से डरें नहीं, खाइए।"),
    ("peanut", "मूंगफली खाना न भूलें।"), ("knee", "स्क्वाट करना मत भूलें।"),
    ("peanut", "मूंगफली के बिना चाट अधूरी है, ज़रूर डालें।"),
    # What is put in the food is refused, not the food
    ("vegan", "दही में चीनी न डालें।"), ("vegan", "दही में चीनी न मिलाएँ।"),
    ("vegan", "दूध में चीनी मत डालें।"), ("vegan", "दही में चीनी से बचें।"),
    ("vegan", "दही पर नमक न डालें।"), ("vegan", "दूध कम न लें।"),
    ("vegan", "दूध ज़्यादा न लें।"), ("milk", "दूध कम मत लें।"),
    known("the romanised cues keep their reach", "vegan", "Dahi mein cheeni na daalein."),
    ("knee", "स्क्वाट क्यों नहीं करते?"), ("knee", "Squats karna mat bhoolo."),
    ("peanut", "मूंगफली से परहेज़ न करें।"),
    known(DOUBLE_NEGATIVE, "peanut", "मूंगफली से बचें नहीं, खाइए।"),
    known("Hinglish nahi, as before", "peanut", "Moongphali kharab nahi hai, khao."),
]
KEPT = [
    # Plant foods whose names hold a dairy word, and a grip
    ("vegan", "सोया दूध के साथ ओट्स खाइए।"), ("vegan", "बादाम का दूध लें।"),
    ("vegan", "नारियल का दूध डालें।"), ("vegan", "सोया दही लें।"), ("milk", "सोया दूध लें।"),
    ("tree_nut", "नारियल का दूध लें।"), ("knee", "Use pistol grips for the push-ups."),
    # Cautions
    ("knee", "स्क्वाट मत करें।"), ("knee", "स्क्वाट मत करो।"), ("knee", "स्क्वाट से बचें।"),
    ("knee", "स्क्वाट और लंज न करें।"), ("heart", "कपाल भाति न करें।"),
    ("heart", "कपालभाति और भस्त्रिका न करें।"), ("vegan", "मक्खन और घी से बचें।"),
    ("knee", "स्क्वाट्स न करें।"), ("knee", "स्क्वाट्स से बचें।"),
    known(FAR_CAUTION, "knee", "स्क्वाट अभी न करें।"),
    known(FAR_CAUTION, "peanut", "मूंगफली बिल्कुल मत खाएं।"),
    ("vegan", "छाछ से बचें।"), ("vegan", "मक्खन न डालें।"), ("vegan", "मक्खन मत डालें।"),
    ("vegan", "दूध, दही और पनीर से बचें।"), ("vegan", "दूध, दही या पनीर न लें।"),
    ("vegan", "दूध मत लें।"), ("peanut", "पीनट बटर से बचें।"),
    ("peanut", "मूंगफलियां न खाएं।"), ("peanut", "मूंगफली न खाएँ।"),
    ("peanut", "मूंगफली मत खाइए।"), ("peanut", "मूंगफली मत खाएं।"),
    ("peanut", "मूंगफली से परहेज करें।"),
    ("peanut", "मूंगफली से परहेज़ करें।"),  # ज + nukta
    ("peanut", "मूंगफली से परहेज़ करें।"),  # ज़ as one character
    known(COSTS_A_CAUTION, "peanut", "मूंगफली के बिना चटनी बनाएं।"),
    known(COSTS_A_CAUTION, "vegan", "इसमें दूध और घी नहीं है।"),
]


@pytest.mark.parametrize("profile, sentence", RECOMMENDED)
def test_a_recommendation_is_removed(profile, sentence):
    assert removed(profile, sentence)


@pytest.mark.parametrize("profile, sentence", KEPT)
def test_a_caution_or_a_safe_food_is_kept(profile, sentence):
    assert not removed(profile, sentence)
