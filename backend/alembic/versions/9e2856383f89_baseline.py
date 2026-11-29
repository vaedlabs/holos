"""Baseline: the whole schema in one revision (R13, 29 Nov 2026).

Replaces the 22 revisions up to 6d7e8f9a0b18, before any deployed database existed: built
on an empty database it dumps the same schema as they did, columns in the same order. A
database built by them is stamped here (`alembic stamp --purge 9e2856383f89`). Later
migrations revise this one.

Revision ID: 9e2856383f89
Revises:
Create Date: 2026-11-29
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "9e2856383f89"
down_revision = None
branch_labels = None
depends_on = None

NOW = sa.text("now()")


def _created(nullable: bool = False) -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW,
                     nullable=nullable)


def _updated() -> sa.Column:
    return sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True)


def _user(nullable: bool = False, name: str = "user_id") -> list:
    return [sa.Column(name, sa.Integer(), nullable=nullable),
            sa.ForeignKeyConstraint([name], ["users.id"], ondelete="CASCADE")]


def upgrade() -> None:
    # Tables with nothing to point at
    op.create_table(
        "deletion_queue",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("prefix", sa.String(length=256), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        _created(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "inflight_leases",
        sa.Column("principal_key", sa.String(length=128), nullable=False),
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("principal_key"),
    )
    op.create_table(
        "principal_flags",
        sa.Column("principal_key", sa.String(length=128), nullable=False),
        sa.Column("crisis_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("principal_key"),
    )
    op.create_table(
        "rate_counters",
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("count", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("key", "window_start"),
    )
    op.create_table(
        "rule_hit_counts",
        sa.Column("rule_id", sa.String(length=40), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("count", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("rule_id", "day"),
    )
    money = sa.Numeric(precision=12, scale=6)
    op.create_table(
        "spend",
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("period", sa.String(length=8), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("tokens_in", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("tokens_out", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("cost_usd", money, server_default="0", nullable=False),
        sa.Column("search_credits", sa.Integer(), server_default="0", nullable=False),
        sa.Column("reserved_usd", money, server_default="0", nullable=False),
        sa.Column("reserved_credits", sa.Integer(), server_default="0", nullable=False),
        sa.CheckConstraint("period IN ('day', 'month')", name="ck_spend_period"),
        sa.PrimaryKeyConstraint("key", "period", "period_start"),
    )
    op.create_table(
        "unresolved_terms",
        sa.Column("term", sa.String(length=40), nullable=False),
        sa.Column("field", sa.String(length=24), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("alerted", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("term", "field", "day"),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("password_hash", sa.String(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        _created(nullable=True),
        _updated(),
        sa.Column("consent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consent_version", sa.String(length=32), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_users_email"), "users", ["email"], unique=True)
    op.create_index(op.f("ix_users_id"), "users", ["id"], unique=False)
    op.create_index(op.f("ix_users_username"), "users", ["username"], unique=True)

    # A person's rows: each goes with the account
    op.create_table(
        "account_imports",
        *_user(),
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        _created(),
        sa.PrimaryKeyConstraint("user_id", "import_id"),
    )
    op.create_table(
        "chat_requests",
        sa.Column("principal_key", sa.String(length=128), nullable=False),
        sa.Column("client_request_id", sa.Uuid(), nullable=False),
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        *_user(nullable=True),
        sa.Column("worker", sa.String(length=128), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        _created(),
        sa.PrimaryKeyConstraint("principal_key", "client_request_id"),
        sa.UniqueConstraint("trace_id"),
    )
    op.create_index(op.f("ix_chat_requests_user_id"), "chat_requests", ["user_id"])
    op.create_table(
        "conversation_messages",
        sa.Column("id", sa.Integer(), nullable=False),
        *_user(),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        _created(nullable=True),
        sa.Column("image_path", sa.String(), nullable=True),
        sa.Column("client_request_id", sa.Uuid(), nullable=True),
        sa.Column("agents", postgresql.ARRAY(sa.String()), nullable=True),
        sa.Column("display", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("trace_id", sa.String(length=64), nullable=True),
        sa.Column("photo_deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "client_request_id", name="uq_conversation_user_request"),
    )
    op.create_index("idx_conversation_user_created", "conversation_messages",
                    ["user_id", "created_at"])
    op.create_index("idx_conversation_user_trace", "conversation_messages",
                    ["user_id", "trace_id"])
    op.create_index(op.f("ix_conversation_messages_id"), "conversation_messages", ["id"])
    op.create_table(
        "gate_decisions",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        *_user(nullable=True),
        sa.Column("rule_id", sa.String(length=40), nullable=False),
        sa.Column("rules_version", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=8), nullable=False),
        sa.Column("item", sa.String(length=200), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        _created(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_gate_decisions_trace_id"), "gate_decisions", ["trace_id"])
    op.create_index(op.f("ix_gate_decisions_user_id"), "gate_decisions", ["user_id"])
    op.create_table(
        "invites",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        _created(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        *_user(nullable=True, name="used_by"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index(op.f("ix_invites_used_by"), "invites", ["used_by"])
    op.create_table(
        "medical_history",
        sa.Column("id", sa.Integer(), nullable=False),
        *_user(),
        sa.Column("conditions", sa.Text(), nullable=True),
        sa.Column("limitations", sa.Text(), nullable=True),
        sa.Column("medications", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        _created(nullable=True),
        _updated(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id"),
    )
    op.create_index(op.f("ix_medical_history_id"), "medical_history", ["id"])
    op.create_table(
        "mental_fitness_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        *_user(),
        sa.Column("activity_date", sa.DateTime(timezone=True), server_default=NOW,
                  nullable=False),
        sa.Column("activity_type", sa.String(), nullable=True),
        sa.Column("duration_minutes", sa.Float(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        _created(nullable=True),
        _updated(),
        sa.Column("warnings", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_mental_fitness_log_user_date", "mental_fitness_logs",
                    ["user_id", "activity_date"])
    op.create_index(op.f("ix_mental_fitness_logs_id"), "mental_fitness_logs", ["id"])
    op.create_table(
        "nutrition_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        *_user(),
        sa.Column("meal_date", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("meal_type", sa.String(), nullable=True),
        sa.Column("foods", sa.Text(), nullable=True),
        sa.Column("calories", sa.Float(), nullable=True),
        sa.Column("macros", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        _created(nullable=True),
        _updated(),
        sa.Column("warnings", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_nutrition_log_user_date", "nutrition_logs", ["user_id", "meal_date"])
    op.create_index(op.f("ix_nutrition_logs_id"), "nutrition_logs", ["id"])
    op.create_table(
        "pending_writes",
        sa.Column("id", sa.Uuid(), nullable=False),
        *_user(),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("profile_hash", sa.String(length=64), nullable=False),
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        _created(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('workout', 'meal', 'practice')",
                           name="ck_pending_writes_kind"),
        sa.CheckConstraint("status IN ('pending', 'committed', 'discarded')",
                           name="ck_pending_writes_status"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_pending_writes_expires_at"), "pending_writes", ["expires_at"])
    op.create_index(op.f("ix_pending_writes_user_id"), "pending_writes", ["user_id"])
    op.create_table(
        "sessions",
        sa.Column("id_hash", sa.String(length=64), nullable=False),
        sa.Column("mode", sa.String(length=8), nullable=False),
        *_user(nullable=True),
        sa.Column("ip_key", sa.String(length=64), nullable=False),
        _created(),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=NOW,
                  nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("mode IN ('guest', 'account')", name="ck_sessions_mode"),
        sa.PrimaryKeyConstraint("id_hash"),
    )
    op.create_index(op.f("ix_sessions_expires_at"), "sessions", ["expires_at"])
    op.create_index(op.f("ix_sessions_ip_key"), "sessions", ["ip_key"])
    op.create_index(op.f("ix_sessions_user_id"), "sessions", ["user_id"])
    op.create_table(
        "traces",
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        sa.Column("session_id_hash", sa.String(length=64), nullable=True),
        *_user(nullable=True),
        sa.Column("route", sa.String(length=16), nullable=False),
        sa.Column("steps", sa.JSON(), nullable=False),
        sa.Column("usage", sa.JSON(), nullable=False),
        sa.Column("success", sa.Boolean(), nullable=False),
        _created(),
        sa.PrimaryKeyConstraint("trace_id"),
    )
    op.create_index(op.f("ix_traces_created_at"), "traces", ["created_at"])
    op.create_index(op.f("ix_traces_user_id"), "traces", ["user_id"])
    op.create_table(
        "user_preferences",
        sa.Column("id", sa.Integer(), nullable=False),
        *_user(),
        sa.Column("goals", sa.Text(), nullable=True),
        sa.Column("dietary_restrictions", sa.Text(), nullable=True),
        sa.Column("location", sa.String(), nullable=True),
        sa.Column("exercise_types", sa.Text(), nullable=True),
        sa.Column("activity_level", sa.String(), nullable=True),
        _created(nullable=True),
        _updated(),
        sa.Column("age", sa.Integer(), nullable=True),
        sa.Column("gender", sa.String(), nullable=True),
        sa.Column("lifestyle", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id"),
    )
    op.create_index(op.f("ix_user_preferences_id"), "user_preferences", ["id"])
    op.create_table(
        "workout_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        *_user(),
        sa.Column("workout_date", sa.DateTime(timezone=True), server_default=NOW,
                  nullable=False),
        sa.Column("exercise_type", sa.String(), nullable=True),
        sa.Column("exercises", sa.Text(), nullable=True),
        sa.Column("duration_minutes", sa.Float(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        _created(nullable=True),
        _updated(),
        sa.Column("warnings", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_workout_log_user_date", "workout_logs", ["user_id", "workout_date"])
    op.create_index(op.f("ix_workout_logs_id"), "workout_logs", ["id"])

    # A chat request's saved stream events go with it
    op.create_table(
        "stream_events",
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("event", sa.String(length=20), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        _created(),
        sa.ForeignKeyConstraint(["trace_id"], ["chat_requests.trace_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("trace_id", "seq"),
    )


def downgrade() -> None:
    # Undoing the baseline drops every table: one mistyped command would empty a database
    # (owner, Part E #81 (8))
    raise RuntimeError(
        "The baseline can't be downgraded: it would drop every table. "
        "To start again, restore a backup (pg_restore) or build an empty database."
    )
