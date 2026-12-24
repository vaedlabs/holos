"""Meal photos deleted 90 days after they were sent (R16; owner, Part E #81): the message keeps
its text and the history says the photo was deleted; only an exact photo key of the message's
own user is ever deleted (the store deletes by prefix); a failed delete is retried; younger
photos, undated messages and anything else stay."""

import logging
import uuid

import pytest
import pytest_asyncio

from app.data.state_store import StateStore
from app.jobs import scheduler
from app.storage.deletion import retry_deletions
from app.storage.images import LocalImageStore, image_key
from app.storage.retention import expire_photos, owned_key

from .accounts import account_app, call
from .test_admission import account, sql
from .test_delete_account import Flaky


@pytest_asyncio.fixture
async def store(async_engine):
    return StateStore(async_engine)


async def _message(engine, user_id: int, key: str | None, days_old: int | None,
                   text: str = "is this ok?") -> int:
    """A person's message with a photo link, sent `days_old` days ago (None: no date)."""
    rows = await sql(engine, (  # clock: test_data_time
        "INSERT INTO conversation_messages (user_id, role, content, image_path, created_at) "
        "VALUES (:u, 'user', :t, :k, CASE WHEN CAST(:d AS int) IS NULL THEN NULL "
        "ELSE now() - make_interval(days => CAST(:d AS int)) END) RETURNING id"),
        u=user_id, t=text, k=key, d=days_old)
    return rows[0][0]


async def _photo(engine, images, user_id: int, days_old: int | None) -> tuple[int, str]:
    key = image_key(user_id)
    await images.put(key, b"jpg")
    return await _message(engine, user_id, key, days_old), key


async def test_a_photo_past_90_days_goes_and_its_message_says_so(store, async_engine, tmp_path):
    images = LocalImageStore(tmp_path)
    me = await account(store, async_engine)
    old, old_key = await _photo(async_engine, images, me.user_id, 91)
    young, young_key = await _photo(async_engine, images, me.user_id, 89)

    assert await expire_photos(async_engine) == 1
    assert await sql(async_engine, "SELECT prefix FROM deletion_queue") == [(old_key,)]
    assert await retry_deletions(async_engine, images) == 1
    assert await images.get(old_key) is None
    assert await images.get(young_key) == b"jpg"
    rows = dict((r[0], r[1:]) for r in await sql(
        async_engine, "SELECT id, image_path, photo_deleted_at IS NOT NULL, content "
        "FROM conversation_messages"))
    assert rows[old] == (None, True, "is this ok?")  # the text stays
    assert rows[young] == (young_key, False, "is this ok?")

    page = (await call(account_app(store, async_engine, images), me, "GET",
                       "/conversation/messages")).json()
    by_id = {m["id"]: m for m in page["messages"]}
    assert by_id[old]["photo_deleted"] is True and by_id[old]["photo"] is None
    assert by_id[young]["photo_deleted"] is False and by_id[young]["photo"]
    assert await expire_photos(async_engine) == 0  # nothing twice


async def test_an_undated_message_keeps_its_photo(store, async_engine, tmp_path):
    """The database dates every message, but one without a date is never taken as old."""
    images = LocalImageStore(tmp_path)
    me = await account(store, async_engine)
    _, key = await _photo(async_engine, images, me.user_id, None)
    assert await expire_photos(async_engine) == 0
    assert await images.get(key) == b"jpg"


async def test_an_old_style_key_goes_too(store, async_engine, tmp_path):
    images = LocalImageStore(tmp_path)
    me = await account(store, async_engine)
    key = f"images/{me.user_id}_0a1b2c3d.jpg"
    await images.put(key, b"jpg")
    await _message(async_engine, me.user_id, key, 200)
    assert await expire_photos(async_engine) == 1
    assert await retry_deletions(async_engine, images) == 1
    assert await images.get(key) is None


@pytest.mark.parametrize("bad", ["users/", "users/{u}/", "", "users/{u}/notahex.jpg",
                                 "users/{u}/../x.jpg", "images/{u}_zz.jpg", "users"])
async def test_only_an_exact_photo_key_is_ever_deleted(store, async_engine, tmp_path, bad):
    """A folder or a malformed link would make the store delete by prefix: never queued, and a
    good photo in the same run still goes."""
    images = LocalImageStore(tmp_path)
    me = await account(store, async_engine)
    _, keep = await _photo(async_engine, images, me.user_id, 30)
    bad_id = await _message(async_engine, me.user_id, bad.format(u=me.user_id), 120)
    gone_id, gone_key = await _photo(async_engine, images, me.user_id, 120)
    assert await expire_photos(async_engine) == 1
    assert await sql(async_engine, "SELECT prefix FROM deletion_queue") == [(gone_key,)]
    assert await sql(async_engine, "SELECT image_path, photo_deleted_at FROM "
                     "conversation_messages WHERE id = :i", i=bad_id) == [
        (bad.format(u=me.user_id), None)]
    await retry_deletions(async_engine, images)
    assert await images.get(keep) == b"jpg"


async def test_another_users_key_is_never_deleted(store, async_engine, tmp_path, caplog):
    images = LocalImageStore(tmp_path)
    me = await account(store, async_engine)
    other = await account(store, async_engine, email="other@example.com")
    theirs = image_key(other.user_id)
    await images.put(theirs, b"jpg")
    odd = await _message(async_engine, me.user_id, theirs, 120)  # my message, their key
    assert await expire_photos(async_engine) == 0
    assert await sql(async_engine, "SELECT count(*) FROM deletion_queue") == [(0,)]
    assert await images.get(theirs) == b"jpg"
    assert f"message {odd}'s key is not its user's" in caplog.text
    assert theirs not in caplog.text and str(other.user_id) not in caplog.text.replace(str(odd), "")


async def test_a_failed_delete_is_retried(store, async_engine, tmp_path):
    images = Flaky(tmp_path, fails=1)
    me = await account(store, async_engine)
    _, key = await _photo(async_engine, images, me.user_id, 95)
    assert await expire_photos(async_engine) == 1
    assert await retry_deletions(async_engine, images) == 0  # the store is down: kept, counted
    assert await sql(async_engine, "SELECT prefix, attempts FROM deletion_queue") == [(key, 1)]
    assert await retry_deletions(async_engine, images) == 1
    assert await images.get(key) is None


async def test_a_run_takes_at_most_a_batch(store, async_engine, tmp_path):
    images = LocalImageStore(tmp_path)
    me = await account(store, async_engine)
    for _ in range(3):
        await _photo(async_engine, images, me.user_id, 100)
    assert await expire_photos(async_engine, batch=2) == 2
    assert await expire_photos(async_engine, batch=2) == 1
    assert await expire_photos(async_engine, batch=2) == 0


async def test_the_job_runs_it_before_the_deletion_retry(async_engine, tmp_path):
    names = list(scheduler.Jobs(async_engine, LocalImageStore(tmp_path)).tasks())
    assert names.index("photo_retention") < names.index("image_deletions")


async def test_the_log_says_how_many_never_which(store, async_engine, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="app.storage.retention")
    images = LocalImageStore(tmp_path)
    me = await account(store, async_engine)
    _, key = await _photo(async_engine, images, me.user_id, 91)
    await expire_photos(async_engine)
    assert "1 photos past 90 days queued" in caplog.text
    assert key not in caplog.text


def test_owned_key():
    hexname = uuid.uuid4().hex
    assert owned_key(f"users/7/{hexname}.jpg", 7)
    assert owned_key("images/7_0a1b2c3d.jpg", 7)
    assert not owned_key(f"users/8/{hexname}.jpg", 7)
    assert not owned_key(f"users/7/{hexname}.jpg/extra", 7)
    assert not owned_key("users/7/", 7)


def test_a_route_left_on_the_default_connection_reaches_the_test_database():
    """The guard in conftest: no integration test can read or write the dev database."""
    import os

    from sqlalchemy.engine import make_url

    from app.data.engine import get_sync_engine

    from .conftest import TEST_URL

    used = get_sync_engine().url.database
    assert used == make_url(TEST_URL).database
    assert used != make_url(os.environ["DATABASE_URL"]).database


async def test_the_query_and_the_code_accept_exactly_the_same_keys(async_engine):
    """The key is checked twice, in the query and in Python: each must hold alone, so a
    loosened one can't hide behind the other."""
    from app.storage.retention import _KEY_SQL, KEY

    hexname = uuid.uuid4().hex
    samples = [f"users/7/{hexname}.jpg", "images/7_0a1b2c3d.jpg", "users/", "users/7/", "",
               f"users/7/{hexname}.jpg/x", f"x/users/7/{hexname}.jpg", "images/7_zz.jpg",
               f"users/7/{hexname.upper()}.jpg", "users/7/../x.jpg", "images/", "users",
               f"users/07/{hexname}.jpg", "images/7_0a1b2c3d.jpgx"]
    for key in samples:
        in_db = (await sql(async_engine, "SELECT CAST(:k AS text) ~ :p", k=key, p=_KEY_SQL))[0][0]
        assert in_db == bool(KEY.fullmatch(key)), key
    assert sum(bool(KEY.fullmatch(k)) for k in samples) == 3  # the two shapes, and a leading 0
