"""A repeated entry waits on the repeat card (Plan C.17, P4.16, Part E #67), end to end
on a real Postgres with scripted models: an entry matching one already logged (a meal
with the same slot that day and a food in common, a workout or practice within 2 hours)
isn't saved; it waits for Log again, Replace or Don't log, and the coach is told what
it matches."""

from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import LOG_CLAIM_RETRY, NOT_LOGGED
from app.agents.schemas import WRITE_ARGS, StagedWrite
from app.config.limits import GUEST_LOGS_SENT
from app.data.state_store import StateStore
from app.storage.logs import insert_log

from .test_admission import account, guest, sql
from .test_chat import (
    Models,
    _events,
    _mental,
    _names,
    _payload,
    _post,
    _route,
    _settled,
    requests_finish,  # noqa: F401  (autouse: requests end before the DB is emptied)
)
from .test_writes import (
    BRIDGES,
    BRIDGES_AS_SENT,
    DAL,
    RICE,
    _ack,
    _calls,
    _confirm,
    _count,
    _discard,
    _lunch,
    _writes_app,
)

LUNCH = {"meal": "lunch", "foods": [DAL]}


@pytest_asyncio.fixture
async def store(async_engine):
    return StateStore(async_engine)


async def _logged(engine, user_id, kind, args, at) -> int:
    """An entry the person logged earlier, dated `at`."""
    write = StagedWrite(kind=kind, args=WRITE_ARGS[kind].model_validate(
        {"activity": None, **args} if kind == "workout" else args))
    async with AsyncSession(engine, expire_on_commit=False) as session:
        log_id = await insert_log(session, user_id, write, at)
        await session.commit()
    return log_id


async def _turn(store, async_engine, me, coach, calls, reply, message="log it", **payload):
    models = Models(router=[_route(coach)], **{coach: [_calls(*calls), reply]})
    app = _writes_app(store, async_engine, models)
    events = _events(await _post(app, me, _payload(message, **payload)))
    await _settled()
    return app, models, events


def _pending(events) -> list[dict]:
    return [d for n, d in events if n == "pending_write"]


# --- What matches ---


async def test_the_same_lunch_twice_waits_with_the_earlier_entry_named(store, async_engine,
                                                                       lunchtime):
    me = await account(store, async_engine)
    earlier = lunchtime - timedelta(hours=1)  # clock: test_data_time
    log_id = await _logged(async_engine, me.user_id, "meal", LUNCH, earlier)
    _, models, events = await _turn(
        store, async_engine, me, "nutrition",
        [("log_meal", {"meal": "lunch", "foods": [RICE, DAL]})],
        _lunch("Your dal is logged. Rice and dal is a good lunch."), "is my lunch logged?")
    assert "committed" not in _names(events) and "logged_note" not in _names(events)
    [card] = _pending(events)
    repeat = card["repeat_of"]
    assert datetime.fromisoformat(repeat.pop("at")) == earlier
    assert repeat == {"summary": "Lunch: Dal", "log_id": str(log_id), "this_turn": False}
    assert await _count(async_engine, "nutrition_logs") == 1
    # The coach is told what it matches, and not to claim anything about it
    tool = models.fakes["nutrition"].calls[1].messages[-1].output
    assert tool["status"] == "held" and tool["code"] == "repeat"
    assert "Lunch: Dal, 11:30 am" in tool["next"]
    # It can be replaced (#67): told as the choice, never the card (E075 (1))
    assert "let it replace the earlier entry" in tool["next"] and "card" not in tool["next"]
    # "Is logged" is removed as ever; the card answers it, and nothing says "not saved"
    text = "".join(d["chunk"] for n, d in events if n == "text")
    assert text == "Rice and dal is a good lunch."
    [end] = [d for n, d in events if n == "section_end"]
    assert NOT_LOGGED not in end.get("warnings", [])


async def test_the_coach_cant_call_a_repeat_no_duplicate_or_point_to_a_missing_card(
        store, async_engine, lunchtime):
    """D064 (Part E #73): "so there's no duplicate" over a Possible repeat card; "Use
    Replace on the card below" in a turn that logged nothing."""
    me = await account(store, async_engine)
    # clock: test_data_time
    await _logged(async_engine, me.user_id, "meal", LUNCH, lunchtime - timedelta(hours=1))
    _, _, events = await _turn(
        store, async_engine, me, "nutrition", [("log_meal", LUNCH)],
        _lunch("It matches the earlier lunch entry, so there's no duplicate. Dal is a good "
               "lunch."))
    assert [n for n in _names(events) if n == "pending_write"] == ["pending_write"]
    assert "".join(d["chunk"] for n, d in events if n == "text") == "Dal is a good lunch."

    # Nothing staged: removed like a "logged" claim, so the coach is asked once more, told
    # nothing was saved (Part E #65), and a correction it meant to log isn't missed silently
    models = Models(router=[_route("nutrition")], nutrition=[
        _lunch("Dal is a good lunch. Use Replace on the card below."),
        _lunch("Dal is a good lunch.")])
    events = _events(await _post(_writes_app(store, async_engine, models), me,
                                 _payload("was my lunch ok?")))
    await _settled()
    assert "pending_write" not in _names(events)
    assert "".join(d["chunk"] for n, d in events if n == "text") == "Dal is a good lunch."
    assert LOG_CLAIM_RETRY in models.fakes["nutrition"].calls[1].messages[-1].text


async def test_a_lunch_named_as_one_food_repeats_the_same_lunch_as_three(
        store, async_engine, lunchtime):
    """Live (Part E #67): the same message sent twice; the coach split the lunch into
    three foods, then named it as one."""
    me = await account(store, async_engine)
    salad = {**RICE, "name": "Cucumber salad", "ingredients": ["cucumber"]}
    await _logged(async_engine, me.user_id, "meal",
                  {"meal": "lunch", "foods": [DAL, RICE, salad]}, lunchtime)
    whole = {**DAL, "name": "Dal, rice and cucumber salad", "ingredients": ["lentils", "rice"]}
    _, _, events = await _turn(store, async_engine, me, "nutrition",
                               [("log_meal", {"meal": "lunch", "foods": [whole]})], _lunch())
    [card] = _pending(events)
    assert card["repeat_of"]["summary"] == "Lunch: Dal, Rice, Cucumber salad"
    assert "committed" not in _names(events)


SNACK = {"meal": "snack", "foods": [DAL]}


@pytest.mark.parametrize("earlier, args, new", [
    (timedelta(days=1), LUNCH, LUNCH),  # yesterday's lunch; clock: test_data_time
    # clock: test_data_time
    (timedelta(hours=4), {"meal": "breakfast", "foods": [DAL]}, LUNCH),  # another meal
    # clock: test_data_time
    (timedelta(hours=1), {"meal": "snack", "foods": [RICE]}, SNACK),  # a snack, no food in common
], ids=["another-day", "another-meal", "another-snack"])
async def test_a_meal_that_isnt_a_repeat_saves(store, async_engine, lunchtime, earlier, args,
                                               new):
    me = await account(store, async_engine)
    await _logged(async_engine, me.user_id, "meal", args, lunchtime - earlier)
    _, _, events = await _turn(store, async_engine, me, "nutrition",
                               [("log_meal", new)], _lunch())
    assert "committed" in _names(events) and _pending(events) == []
    assert await _count(async_engine, "nutrition_logs") == 2


async def test_a_second_lunch_with_another_food_waits(store, async_engine, lunchtime):
    """D065 (a): "it was poha, not upma" saved a second breakfast; a second main meal that
    day now waits on the repeat card, to replace the first (owner, 30 Nov 2026)."""
    me = await account(store, async_engine)
    # clock: test_data_time
    await _logged(async_engine, me.user_id, "meal", {"meal": "lunch", "foods": [RICE]},
                  lunchtime - timedelta(hours=1))
    _, _, events = await _turn(store, async_engine, me, "nutrition",
                               [("log_meal", LUNCH)], _lunch())
    [card] = _pending(events)
    assert card["repeat_of"]["summary"] == "Lunch: Rice" and "committed" not in _names(events)
    assert await _count(async_engine, "nutrition_logs") == 1


@pytest.mark.parametrize("hours, held", [(1, True), (2, True), (3, False), (-1.5, True)])
async def test_a_workout_repeats_only_within_2_hours(store, async_engine, lunchtime, hours,
                                                    held):
    me = await account(store, async_engine)
    # clock: test_data_time
    await _logged(async_engine, me.user_id, "workout", BRIDGES, lunchtime - timedelta(hours=hours))
    _, _, events = await _turn(store, async_engine, me, "physical",
                               [("log_workout", BRIDGES)], _ack())
    assert bool(_pending(events)) is held
    assert ("committed" in _names(events)) is not held


async def test_another_exercise_or_activity_isnt_a_repeat(store, async_engine, lunchtime):
    me = await account(store, async_engine)
    hour_ago = lunchtime - timedelta(hours=1)  # clock: test_data_time
    await _logged(async_engine, me.user_id, "workout", BRIDGES, hour_ago)
    archery = {"catalogue_id": "other_activity", "activity": "Archery", "sets": None,
               "reps": None, "duration_s": 3600, "note": ""}
    await _logged(async_engine, me.user_id, "workout", archery, hour_ago)
    dance = {**archery, "activity": "Salsa class"}
    _, _, events = await _turn(store, async_engine, me, "physical",
                               [("log_workout", dance)], _ack())
    assert "committed" in _names(events) and _pending(events) == []


async def test_someone_elses_entry_is_never_a_repeat(store, async_engine, lunchtime):
    other = await account(store, async_engine, email="other@example.com")
    await _logged(async_engine, other.user_id, "workout", BRIDGES, lunchtime)
    me = await account(store, async_engine)
    _, _, events = await _turn(store, async_engine, me, "physical",
                               [("log_workout", BRIDGES)], _ack())
    assert "committed" in _names(events) and _pending(events) == []


async def test_a_practice_repeats_too(store, async_engine, lunchtime):
    me = await account(store, async_engine)
    meditation = {"catalogue_id": "box_breathing", "duration_min": 10, "note": ""}
    # clock: test_data_time
    await _logged(async_engine, me.user_id, "practice", meditation, lunchtime - timedelta(hours=1))
    _, _, events = await _turn(store, async_engine, me, "mental",
                               [("log_practice", meditation)], _mental(),
                               "was that a good practice to log?")
    [card] = _pending(events)
    assert card["repeat_of"]["summary"].endswith(": 10 min")


async def test_two_repeats_in_one_message_both_wait(store, async_engine, lunchtime):
    """One card on the screen (the app groups an answer's repeats); two entries here."""
    me = await account(store, async_engine)
    # clock: test_data_time
    await _logged(async_engine, me.user_id, "meal", LUNCH, lunchtime - timedelta(hours=1))
    snack = {"meal": "snack", "foods": [RICE]}
    # clock: test_data_time
    await _logged(async_engine, me.user_id, "meal", snack, lunchtime - timedelta(hours=2))
    _, _, events = await _turn(store, async_engine, me, "nutrition",
                               [("log_meal", LUNCH), ("log_meal", snack)], _lunch(),
                               "how's my day looking?")
    cards = _pending(events)
    assert [c["repeat_of"]["summary"] for c in cards] == ["Lunch: Dal", "Snack: Rice"]
    assert "committed" not in _names(events)
    assert await _count(async_engine, "nutrition_logs") == 2


async def test_one_activity_logged_twice_in_one_turn_waits_once(store, async_engine):
    """D052: two log calls for one activity in one message."""
    me = await account(store, async_engine)
    app, models, events = await _turn(store, async_engine, me, "physical",
                                      [("log_workout", BRIDGES), ("log_workout", BRIDGES)],
                                      _ack())
    [committed] = [d for n, d in events if n == "committed"]
    assert len(committed["writes"]) == 1
    [card] = _pending(events)
    assert card["repeat_of"]["this_turn"] is True and card["repeat_of"]["log_id"] is None
    tool = models.fakes["physical"].calls[1].messages[-1].output
    assert "replace" not in tool["next"] and "Don't mention the choice" in tool["next"]
    # Nothing to replace: it isn't saved until the turn is
    response = await _confirm(app, me, card["write_id"], {"replace": True})
    assert response.status_code == 400
    assert await sql(async_engine, "SELECT status FROM pending_writes") == [("pending",)]


# --- Log again, Replace, Don't log ---


async def _repeat(store, async_engine, lunchtime):
    me = await account(store, async_engine)
    old_id = await _logged(async_engine, me.user_id, "workout", BRIDGES,  # clock: test_data_time
                           lunchtime - timedelta(hours=1))
    app, _, events = await _turn(store, async_engine, me, "physical",
                                 [("log_workout", BRIDGES)], _ack())
    [card] = _pending(events)
    return app, me, old_id, card["write_id"]


async def test_log_again_saves_it_once(store, async_engine, lunchtime):
    app, me, _, write_id = await _repeat(store, async_engine, lunchtime)
    first = await _confirm(app, me, write_id)
    again = await _confirm(app, me, write_id)
    assert first.status_code == again.status_code == 200 and first.json() == again.json()
    assert await _count(async_engine, "workout_logs") == 2


async def test_replace_deletes_the_earlier_entry_as_it_logs_this_one(store, async_engine,
                                                                    lunchtime):
    """D052: "the chai was at 11:30" changes the entry instead of adding one."""
    app, me, old_id, write_id = await _repeat(store, async_engine, lunchtime)
    response = await _confirm(app, me, write_id, {"replace": True})
    assert response.status_code == 200
    [(new_id,)] = await sql(async_engine, "SELECT id FROM workout_logs")
    assert new_id != old_id
    assert response.json()["writes"][0]["write_id"] == str(new_id)


@pytest.mark.parametrize("given, kept", [
    (None, True),  # no time given: 1 pm was only guessed, so the earlier 12:34 stands
    (("12:50", "pm"), False),  # a time the person gave wins
], ids=["guessed", "given"])
async def test_replace_keeps_the_earlier_time_over_a_guessed_one(store, async_engine,
                                                                 lunchtime, given, kept):
    """D064: a correction moved breakfast from 9:34 to 8:00, the slot's usual time; the
    card has no time to pick, so it sends the guessed one (Part E #73)."""
    me = await account(store, async_engine)
    day = lunchtime - timedelta(days=1)  # clock: test_data_time
    earlier = day.replace(hour=12, minute=34)
    await _logged(async_engine, me.user_id, "meal", LUNCH, earlier)
    when = {"day": "yesterday", "time": given and given[0], "ampm": given and given[1],
            "part": None}
    app, _, events = await _turn(store, async_engine, me, "nutrition",
                                 [("log_meal", {**LUNCH, "when": when})], _lunch())
    [card] = _pending(events)
    assert card["time_guessed"] is kept
    # As the repeat card sends it: the card's own time
    response = await _confirm(app, me, card["write_id"], {"replace": True, "at": card["at"]})
    assert response.status_code == 200
    expected = earlier if kept else day.replace(hour=12, minute=50)
    assert await sql(async_engine, "SELECT meal_date FROM nutrition_logs") == [(expected,)]


async def test_replace_after_the_earlier_entry_was_deleted_still_logs(store, async_engine,
                                                                     lunchtime):
    app, me, old_id, write_id = await _repeat(store, async_engine, lunchtime)
    await sql(async_engine, f"DELETE FROM workout_logs WHERE id = {old_id}")
    assert (await _confirm(app, me, write_id, {"replace": True})).status_code == 200
    assert await _count(async_engine, "workout_logs") == 1


async def test_dont_log_keeps_only_the_earlier_entry(store, async_engine, lunchtime):
    app, me, old_id, write_id = await _repeat(store, async_engine, lunchtime)
    assert (await _discard(app, me, write_id)).status_code == 200
    assert await sql(async_engine, "SELECT id FROM workout_logs") == [(old_id,)]


async def test_replace_only_on_a_repeat(store, async_engine):
    me = await account(store, async_engine)
    app, _, events = await _turn(store, async_engine, me, "nutrition",
                                 [("log_meal", {**LUNCH, "when": {
                                     "day": "yesterday", "time": None, "ampm": None,
                                     "part": None}})], _lunch())
    [card] = _pending(events)  # held for the time only
    response = await _confirm(app, me, card["write_id"], {"replace": True})
    assert response.status_code == 400
    assert await _count(async_engine, "nutrition_logs") == 0


# --- Guests: the entries their browser sends ---


def _guest_log(args, at, log_id="g1") -> dict:
    return {"id": log_id, "at": at.isoformat(),
            "entry": {"kind": "workout", "args": args, "warnings": []}}


async def test_a_guest_repeat_of_an_entry_the_browser_sent_waits(store, async_engine,
                                                                 lunchtime):
    me = await guest(store)
    sent = [_guest_log(BRIDGES_AS_SENT, lunchtime - timedelta(hours=1)),  # clock: test_data_time
            {"entry": {"kind": "nope"}, "at": "yesterday"}]  # unreadable: skipped
    _, _, events = await _turn(store, async_engine, me, "physical",
                               [("log_workout", BRIDGES)], _ack(), guest_logs=sent)
    assert "committed" not in _names(events)
    [card] = _pending(events)
    assert card["repeat_of"]["log_id"] == "g1"
    assert card["entry"]["repeat_of"]["log_id"] == "g1"  # the browser keeps it to replace


async def test_a_guest_entry_outside_the_window_saves(store, async_engine, lunchtime):
    me = await guest(store)
    sent = [_guest_log(BRIDGES_AS_SENT, lunchtime - timedelta(hours=5))]  # clock: test_data_time
    _, _, events = await _turn(store, async_engine, me, "physical",
                               [("log_workout", BRIDGES)], _ack(), guest_logs=sent)
    assert "committed" in _names(events) and _pending(events) == []


async def test_guest_logs_are_capped_and_only_for_guests(store, async_engine, lunchtime):
    sent = [_guest_log(BRIDGES_AS_SENT, lunchtime)] * (GUEST_LOGS_SENT + 1)
    models = Models()
    app = _writes_app(store, async_engine, models)
    response = await _post(app, await guest(store), _payload("hi", guest_logs=sent))
    assert response.status_code == 400
    me = await account(store, async_engine)
    response = await _post(app, me, _payload("hi", guest_logs=sent[:1]))
    assert response.status_code == 400 and "logs" in response.json()["message"]
