"""A worker's death by signal: its lock replaces the heartbeat and the lease TTL (R24, E097).

Each process holds an advisory lock keyed by a number from `worker_keys`; a request and its
leases carry its worker's key, and a lease is held while that worker's lock is held and the
request deadline (from `taken_at`) hasn't passed. The lease row carries both, so a competing
upsert re-reads them at their latest version (a subquery would read its statement's older
snapshot). `worker`, `heartbeat_at` and the leases' `expires_at` go. Leases in flight are
dropped: they belong to requests of the old code.

Revision ID: d4e6f8a0b2c4
Revises: b7c1e4d2a9f0
Create Date: 2026-12-23
"""

import sqlalchemy as sa

from alembic import op

revision = "d4e6f8a0b2c4"
down_revision = "b7c1e4d2a9f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keys fit pg_advisory_lock(int, int); a key is never reused while its process could live
    op.execute("CREATE SEQUENCE worker_keys AS integer MINVALUE 1 MAXVALUE 2147483647 CYCLE")
    op.add_column("chat_requests", sa.Column("worker_key", sa.Integer(), nullable=True))
    op.drop_column("chat_requests", "worker")
    op.drop_column("chat_requests", "heartbeat_at")
    op.execute("DELETE FROM inflight_leases")
    op.drop_column("inflight_leases", "expires_at")
    op.add_column("inflight_leases", sa.Column("worker_key", sa.Integer(), nullable=True))
    op.add_column("inflight_leases",
                  sa.Column("taken_at", sa.DateTime(timezone=True),
                            server_default=sa.text("clock_timestamp()"), nullable=False))


def downgrade() -> None:
    op.execute("DELETE FROM inflight_leases")
    op.drop_column("inflight_leases", "taken_at")
    op.drop_column("inflight_leases", "worker_key")
    op.add_column("inflight_leases",
                  sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False))
    op.add_column("chat_requests",
                  sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("chat_requests", sa.Column("worker", sa.String(128), nullable=True))
    op.drop_column("chat_requests", "worker_key")
    op.execute("DROP SEQUENCE worker_keys")
