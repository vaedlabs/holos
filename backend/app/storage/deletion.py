"""Deleting an account (Plan C.18), and every photo that must go (C.19).

    await delete_account(engine, user_id, store)   # rows now, images after commit
    ids = await queue_deletions(conn, keys)        # in the transaction that drops their rows
    await delete_queued(engine, store, ids)        # after its commit
    await hold_photo(conn, key)                    # before a turn's photo is stored
    kept = await keep_photo(session, key)          # in the transaction that saves the turn
    await retry_deletions(engine, store)           # the 2-minute job (P4.11)

The store isn't in Postgres's transaction, and a commit whose reply is lost may have been
applied. So what must go is in `deletion_queue` before anything depends on an answer: the
transaction that drops a row queues its photo, and the one that saves a turn takes its photo
off the queue. Whatever Holos was told, the database says which photos stay (R22).

One transaction deletes the user, whose rows cascade (C.11 †), and every row keyed by
the account's principal key, which has no foreign key: leases, crisis flag, rate
counters, spend. It queues the account's `users/{id}/` prefix and any image from before
P4.9 (`images/{id}_….jpg`). They are deleted after the commit; the job does any that are left,
so the account is gone at once and its images soon after.
"""

import logging
from typing import Any, cast

from botocore.exceptions import ConnectionError as StoreConnectionError
from botocore.exceptions import HTTPClientError
from sqlalchemy import CursorResult, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.config.limits import PHOTO_HELD
from app.storage.images import ImageStore, user_prefix

log = logging.getLogger(__name__)

MAX_ERROR = 500
# `attempts` of a photo whose turn isn't saved yet: the job leaves it to the turn for PHOTO_HELD
HELD = -1
# The store did not answer (no connection, or no reply in time): not a reply that refused one
# prefix, which the next may not meet. A run stops at the first (R22)
STORE_UNREACHABLE = (StoreConnectionError, HTTPClientError)


async def delete_account(engine: AsyncEngine, user_id: int, store: ImageStore) -> None:
    key = f"user:{user_id}"
    async with engine.begin() as conn:
        old = (await conn.execute(text(
            "SELECT image_path FROM conversation_messages WHERE user_id = :u "
            "AND image_path IS NOT NULL AND image_path NOT LIKE 'users/%'"),
            {"u": user_id})).scalars().all()
        for table, column in (("inflight_leases", "principal_key"),
                              ("principal_flags", "principal_key"),
                              ("chat_requests", "principal_key")):
            await conn.execute(text(f"DELETE FROM {table} WHERE {column} = :k"), {"k": key})
        for table in ("rate_counters", "spend"):  # "user:7" and "user:7:minute", not "user:70"
            await conn.execute(text(
                f"DELETE FROM {table} WHERE key = :k OR starts_with(key, :p)"),
                {"k": key, "p": f"{key}:"})
        await conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})
        ids = await queue_deletions(conn, [user_prefix(user_id), *sorted(set(old))])
    await delete_queued(engine, store, ids)


async def queue_deletions(conn: AsyncConnection | AsyncSession, prefixes: list[str],
                          attempts: int = 0) -> list[int]:
    if not prefixes:
        return []
    return list((await conn.execute(text(
        "INSERT INTO deletion_queue (prefix, attempts) "
        "SELECT unnest(CAST(:p AS text[])), :a RETURNING id"),
        {"p": prefixes, "a": attempts})).scalars())


async def hold_photo(conn: AsyncConnection | AsyncSession, key: str) -> None:
    """Committed before the photo is stored: a turn that isn't saved leaves it to the job."""
    await queue_deletions(conn, [key], HELD)


async def keep_photo(session: AsyncSession, key: str) -> bool:
    """In the turn's transaction: kept if and only if that commits. False if the job deleted
    it already (its turn took longer than PHOTO_HELD)."""
    result = await session.execute(text("DELETE FROM deletion_queue WHERE prefix = :p"),
                                   {"p": key})
    # A DELETE's result is a CursorResult, typed as a plain Result
    return cast("CursorResult[Any]", result).rowcount > 0


async def delete_queued(engine: AsyncEngine, store: ImageStore, ids: list[int]) -> None:
    """Now, after the commit that queued them. They are gone for the person already, and the
    job has any that are left: a failure here is never theirs."""
    try:
        for id_ in ids:
            error = await _delete(engine, store, id_)
            if error is not None:
                log.warning("image delete failed, queued: %s", type(error).__name__)
            if isinstance(error, STORE_UNREACHABLE):
                break
    except Exception:
        log.warning("queued image deletes left to the job", exc_info=True)


async def retry_deletions(engine: AsyncEngine, store: ImageStore, limit: int = 100) -> int:
    """Each queued prefix once; done ones leave the queue. Returns how many left it."""
    async with engine.connect() as conn:
        ids = (await conn.execute(text(
            "SELECT id FROM deletion_queue WHERE attempts > :held "
            "OR created_at < now() - :age ORDER BY id LIMIT :n"),
            {"held": HELD, "age": PHOTO_HELD, "n": limit})).scalars().all()
    done = 0
    for id_ in ids:
        error = await _delete(engine, store, id_)
        if isinstance(error, STORE_UNREACHABLE):
            break  # silent for this one, so for the rest: they wait for the next run
        done += error is None
    return done


async def _delete(engine: AsyncEngine, store: ImageStore, id_: int) -> Exception | None:
    """One queued prefix, under its row's lock: a turn saving it at this moment holds the lock
    (it is skipped then), and one that comes later finds it gone. The store's error, or None."""
    async with engine.begin() as conn:
        prefix = await conn.scalar(text(
            "SELECT prefix FROM deletion_queue WHERE id = :i FOR UPDATE SKIP LOCKED"),
            {"i": id_})
        if prefix is None:
            return None
        try:
            await store.delete_prefix(prefix)
        except Exception as error:  # any storage failure: the job retries it
            await conn.execute(text(
                "UPDATE deletion_queue SET attempts = attempts + 1, last_error = :e "
                "WHERE id = :i"), {"e": repr(error)[:MAX_ERROR], "i": id_})
            return error
        await conn.execute(text("DELETE FROM deletion_queue WHERE id = :i"), {"i": id_})
    return None
