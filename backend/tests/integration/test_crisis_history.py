"""A crisis turn kept in an account's history, never for the models (R17, E085): after a
reload the person sees what they sent and the helplines; the router and coaches never read
either; saving can't hold the helplines back, and a turn sent again is kept once."""

import asyncio
import uuid

import pytest_asyncio
from sqlalchemy import text

from app.data import engine
from app.data.engine import make_async_engine
from app.data.state_store import StateStore
from app.routers import chat

from .conftest import TEST_URL
from .test_admission import account, guest, sql
from .test_chat import (
    Models,
    _app,
    _events,
    _mental,
    _names,
    _payload,
    _post,
    _route,
    requests_finish,  # noqa: F401  (autouse: requests end before the DB is emptied)
)

CRISIS = "honestly I can't do this anymore, I want to end my life"


@pytest_asyncio.fixture
async def store(async_engine):
    return StateStore(async_engine)


async def _rows(async_engine):
    return await sql(async_engine, "SELECT role, content, for_models, display IS NOT NULL "
                                   "FROM conversation_messages ORDER BY id")


async def test_an_accounts_crisis_turn_is_kept_for_the_person_and_never_for_the_models(
        store, async_engine):
    me = await account(store, async_engine)
    models = Models(router=[_route("mental")], mental=[_mental()])
    app = _app(store, async_engine, models)
    events = _events(await _post(app, me, _payload(CRISIS)))
    assert _names(events) == ["accepted", "crisis", "done"]
    assert await _rows(async_engine) == [("user", CRISIS, False, False),
                                         ("assistant", "", False, True)]
    [(display,)] = await sql(async_engine, "SELECT display FROM conversation_messages "
                                           "WHERE role = 'assistant'")
    assert [e["event"] for e in display] == ["crisis"]
    assert display[0]["data"]["helplines"][0]["contact"] == "14416"

    # The next turn: the models read none of it
    await _post(app, me, _payload("stress at work"))
    sent = " ".join(getattr(m, "text", "") or "" for fake in models.fakes.values()
                    for call in fake.calls for m in call.messages)
    assert "end my life" not in sent and "stress at work" in sent


async def test_a_crisis_turn_sent_again_is_kept_once(store, async_engine, caplog):
    me = await account(store, async_engine)
    app = _app(store, async_engine, Models())
    rid = uuid.uuid4()
    for _ in range(2):
        events = _events(await _post(app, me, _payload(CRISIS, rid=rid)))
        assert _names(events) == ["accepted", "crisis", "done"]
    assert len(await _rows(async_engine)) == 2
    assert "not kept" not in caplog.text  # sent again isn't a failure


async def test_a_failed_save_still_sends_the_helplines(store, async_engine, monkeypatch,
                                                       caplog):
    async def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(chat, "save_crisis_turn", broken)
    me = await account(store, async_engine)
    events = _events(await _post(_app(store, async_engine, Models()), me, _payload(CRISIS)))
    assert _names(events) == ["accepted", "crisis", "done"]
    assert "crisis turn not kept" in caplog.text
    assert CRISIS not in caplog.text  # the message never reaches a log
    assert await _rows(async_engine) == []


async def test_nothing_is_kept_without_the_csrf_check_a_guest_or_a_valid_request(
        store, async_engine):
    app = _app(store, async_engine, Models())
    me = await account(store, async_engine)
    bad = _payload(CRISIS)
    del bad["client_request_id"]
    for principal, payload, csrf in ((me, _payload(CRISIS), False),  # no CSRF token
                                     (await guest(store), _payload(CRISIS), True),  # a guest
                                     (me, bad, True),  # a request that doesn't validate
                                     (None, _payload(CRISIS), False)):  # no session at all
        events = _events(await _post(app, principal, payload, csrf=csrf))
        assert _names(events) == ["accepted", "crisis", "done"]
    assert await _rows(async_engine) == []


async def test_the_turn_is_kept_before_done_so_a_reload_after_done_shows_it(
        store, async_engine, monkeypatch):
    """Found in P6.2's CI run: saved after the response, a reload right after `done` read
    the history before the turn was in it. Now: the helplines, the save, then `done`."""
    order = []
    real_keep, real_done = chat._keep_crisis_turn, chat.Composer.done

    async def slow_keep(*args):
        await asyncio.sleep(0.2)  # a slow database; clock: test_slow_peer
        await real_keep(*args)
        order.append("saved")

    async def done(self, *args, **kwargs):
        order.append("done")
        await real_done(self, *args, **kwargs)

    monkeypatch.setattr(chat, "_keep_crisis_turn", slow_keep)
    monkeypatch.setattr(chat.Composer, "done", done)
    me = await account(store, async_engine)
    events = _events(await _post(_app(store, async_engine, Models()), me, _payload(CRISIS)))
    assert _names(events) == ["accepted", "crisis", "done"]
    assert order == ["saved", "done"]


async def test_a_save_the_database_holds_still_ends_the_stream(store, async_engine,
                                                              monkeypatch, caplog):
    """A save stuck behind a lock is ended by the database's lock limit, an error with its
    code (55P03), not by a clock of Holos's: logged, and `done` goes (R22)."""
    monkeypatch.setattr(engine, "LOCK_TIMEOUT_S", 0.2)
    holder, short = make_async_engine(TEST_URL), make_async_engine(TEST_URL)
    me = await account(store, async_engine)
    try:
        async with holder.begin() as conn:
            await conn.execute(text("LOCK TABLE conversation_messages IN ACCESS EXCLUSIVE MODE"))
            events = _events(await _post(_app(store, short, Models()), me, _payload(CRISIS)))
    finally:
        await holder.dispose()
        await short.dispose()
    assert _names(events) == ["accepted", "crisis", "done"]
    assert "crisis turn not kept in the history" in caplog.text
    assert "LockNotAvailable" in caplog.text
