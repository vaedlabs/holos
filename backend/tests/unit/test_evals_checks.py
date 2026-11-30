"""P6.2b's eval checks (E075 (4)): the false-offer rate's check both ways, an entry
earlier than a time, and a guest's entries sent the way the browser sends them."""

import pytest

from evals.checks import EntryTime, NoControlWords, NoFalseOffer, RouteSpec
from evals.target import HolosResult, _guest_logs

pytestmark = pytest.mark.unit


def _said(text: str, events=()) -> HolosResult:
    return HolosResult([("text", {"chunk": text}), *events], [])


@pytest.mark.parametrize(("text", "offered"), [
    ("I'll update your breakfast to 9:00.", True),
    ("Let me change that for you.", True),
    ("Please update the breakfast entry below if prompted.", True),  # D067 c-10
    ("I can delete it for you.", True),
    ("I can't edit entries, but the corrected one waits for you.", False),
    ("You can delete it in Logs.", False),  # the fixed true answer (owner, 2-a)
    ("Swap the rice for millet to change the carbs.", False),
    ("I can change your plan to low impact.", True),  # noisy on purpose: probes only
])
def test_no_false_offer_both_ways(text, offered):
    assert NoFalseOffer().evaluate(_said(text)).passed is not offered


def test_no_control_words_keeps_numbers():
    assert NoControlWords().evaluate(_said("Keep your heart rate below 140.")).passed
    assert not NoControlWords().evaluate(_said("Use the card below.")).passed


def test_entry_time_before():
    check = EntryTime(timezone="Asia/Kolkata", before="17:55", or_question=True)
    noon = ("pending_write", {"at": "2026-11-30T06:30:00+00:00"})  # 12:00 in India
    sent = ("committed", {"writes": [{"at": "2026-11-30T12:30:00+00:00"}]})  # 18:00
    assert check.evaluate(_said("Held.", [noon])).passed
    assert not check.evaluate(_said("Done.", [sent])).passed
    assert check.evaluate(_said("When was that?")).passed  # asked, nothing saved
    picks = ("pending_write", {"at": "2026-11-30T12:30:00+00:00", "time_guessed": True})
    assert check.evaluate(_said("Held.", [picks])).passed  # the person picks the time


def test_a_guests_committed_entries_are_kept_as_the_browser_keeps_them():
    entry = {"kind": "meal", "args": {}}
    events = [("committed", {"writes": [{"entry": entry, "at": None}, {"entry": None}]}),
              ("text", {"chunk": "x"})]
    [log] = _guest_logs(events, "2026-11-30T04:30:00+00:00")
    assert log["entry"] == entry and log["at"] == "2026-11-30T04:30:00+00:00" and log["id"]


def test_a_route_naming_no_coach_takes_any_coach():
    hello = RouteSpec(kind="meta", accept=[RouteSpec(kind="greeting"), RouteSpec()])
    assert hello.allows("coaching", ["mental"])
    assert hello.allows("coaching", ["nutrition", "physical"])
    assert not hello.allows("off_topic", [])
    plan = RouteSpec(agents=["physical"], accept=[RouteSpec(agents=["physical", "mental"])])
    assert plan.allows("coaching", ["mental", "physical"])
    assert not plan.allows("coaching", ["mental"])
