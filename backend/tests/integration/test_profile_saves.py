"""Saving preferences and medical history (C.8): nothing before the first save; the first
save creates the record; a later save changes only the fields it sends (R10f moved this from
app/services/ into the two routers, unchanged)."""

from app.data.state_store import StateStore

from .accounts import call
from .test_admission import account
from .test_database_down import _crud_app


async def _app(async_engine, clean):
    store = StateStore(async_engine)
    me = await account(store, async_engine)
    return _crud_app(store, async_engine, clean), me


async def test_medical_history_changes_only_the_fields_sent(async_engine, clean):
    app, me = await _app(async_engine, clean)
    assert (await call(app, me, "GET", "/medical/history")).status_code == 404
    first = await call(app, me, "POST", "/medical/history",
                       json={"conditions": "knee ligament injury", "medications": "none"})
    assert first.status_code == 201
    await call(app, me, "POST", "/medical/history", json={"limitations": "no jumping"})
    saved = (await call(app, me, "GET", "/medical/history")).json()
    assert (saved["conditions"], saved["limitations"], saved["medications"], saved["notes"]) == (
        "knee ligament injury", "no jumping", "none", None)


async def test_preferences_change_only_the_fields_sent(async_engine, clean):
    app, me = await _app(async_engine, clean)
    assert (await call(app, me, "GET", "/preferences")).status_code == 404
    first = await call(app, me, "POST", "/preferences",
                       json={"goals": "strength", "dietary_restrictions": "vegetarian", "age": 34})
    assert first.status_code == 200
    await call(app, me, "POST", "/preferences", json={"activity_level": "moderate"})
    saved = (await call(app, me, "GET", "/preferences")).json()
    assert (saved["goals"], saved["dietary_restrictions"], saved["age"],
            saved["activity_level"]) == ("strength", "vegetarian", 34, "moderate")
