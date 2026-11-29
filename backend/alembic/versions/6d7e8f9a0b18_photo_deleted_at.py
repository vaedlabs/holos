"""conversation_messages: when a photo was deleted after 90 days (R16, Part E #81)

The retention task clears a message's photo link; this says it did, so the history shows
"Photo deleted after 90 days" rather than looking as if no photo was sent. Nullable and
added empty: no table rewrite.

Revision ID: 6d7e8f9a0b18
Revises: 5c6d7e8f9a07
Create Date: 2026-11-29
"""

import sqlalchemy as sa

from alembic import op

revision = "6d7e8f9a0b18"
down_revision = "5c6d7e8f9a07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversation_messages",
                  sa.Column("photo_deleted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    # The notes go; the photos stay deleted
    op.drop_column("conversation_messages", "photo_deleted_at")
