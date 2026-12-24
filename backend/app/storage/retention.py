"""Meal photos are deleted 90 days after they were sent; the message keeps its text (R16;
owner, 28–29 Nov 2026, Part E #81).

A task of the 2-minute job, under its lock, run before the deletion retry. In one transaction:
the messages whose photo is older than PHOTO_RETENTION_DAYS by the database's clock (at most
PHOTO_RETENTION_BATCH, rows locked so a "clear history" or an account deletion at the same
moment doesn't collide), each key checked, the link cleared, `photo_deleted_at` set (the
history shows a note), and the key queued in `deletion_queue`; `retry_deletions` then deletes
the files and retries any that fail. So a photo is never left with nothing to delete it: the
transaction changes everything or nothing, and the queue keeps trying.

The store deletes by prefix, so a stored link of "users/" or "users/7/" would delete every
photo, or a person's: only an exact single-photo key is ever queued, checked twice (in the
query and here), and its user ID must be the message's own. Log lines carry counts, and a
refused message's ID, never a key or a user.
"""

import logging
import re

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config.limits import PHOTO_RETENTION_BATCH, PHOTO_RETENTION_DAYS

log = logging.getLogger(__name__)

# users/{id}/{uuid hex}.jpg (P4.9), or images/{id}_{8 hex}.jpg from before it
KEY = re.compile(r"users/(\d+)/[0-9a-f]{32}\.jpg|images/(\d+)_[0-9a-f]{8}\.jpg")
_KEY_SQL = r"^(users/[0-9]+/[0-9a-f]{32}\.jpg|images/[0-9]+_[0-9a-f]{8}\.jpg)$"

# clock: data_rules
_DUE = text("""
    SELECT id, user_id, image_path FROM conversation_messages
    WHERE image_path IS NOT NULL AND image_path ~ :pattern
      AND created_at IS NOT NULL AND created_at < now() - make_interval(days => :days)
    ORDER BY id LIMIT :n FOR UPDATE SKIP LOCKED""")
# clock: data_rules
_ODD = text("""
    SELECT count(*) FROM conversation_messages
    WHERE image_path IS NOT NULL AND image_path !~ :pattern
      AND created_at < now() - make_interval(days => :days)""")


def owned_key(key: str, user_id: int) -> bool:
    """An exact single-photo key, and the message's own user's: nothing else is deleted."""
    m = KEY.fullmatch(key)
    return m is not None and int(m.group(1) or m.group(2)) == user_id


async def expire_photos(engine: AsyncEngine, days: int = PHOTO_RETENTION_DAYS,
                        batch: int = PHOTO_RETENTION_BATCH) -> int:
    """Clear and queue one batch of expired photos; how many were queued."""
    async with engine.begin() as conn:
        rows = (await conn.execute(_DUE, {"pattern": _KEY_SQL, "days": days, "n": batch})).all()
        due = []
        for row in rows:
            if owned_key(row.image_path, row.user_id):
                due.append(row)
            else:  # another user's ID in the key: never deleted, left for a person to look at
                log.error("photo retention: message %d's key is not its user's; not deleted",
                          row.id)
        if due:
            await conn.execute(text(
                "UPDATE conversation_messages SET image_path = NULL, photo_deleted_at = now() "
                "WHERE id = ANY(:ids)"), {"ids": [r.id for r in due]})
            await conn.execute(text(
                "INSERT INTO deletion_queue (prefix, attempts) "
                "SELECT unnest(CAST(:keys AS text[])), 0"),
                {"keys": [r.image_path for r in due]})
        odd = await conn.scalar(_ODD, {"pattern": _KEY_SQL, "days": days})
    if odd:
        log.error("photo retention: %d old photo links aren't a photo key; not deleted", odd)
    if due:
        log.info("photo retention: %d photos past %d days queued for deletion", len(due), days)
    return len(due)
