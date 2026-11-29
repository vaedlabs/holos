"""A message the models never read: a crisis turn kept in the person's history (R17, E085).

Every existing message stays readable by the models (the default).

Revision ID: b7c1e4d2a9f0
Revises: 9e2856383f89
Create Date: 2026-11-30
"""

import sqlalchemy as sa

from alembic import op

revision = "b7c1e4d2a9f0"
down_revision = "9e2856383f89"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversation_messages",
                  sa.Column("for_models", sa.Boolean(), server_default=sa.true(),
                            nullable=False))


def downgrade() -> None:
    op.drop_column("conversation_messages", "for_models")
