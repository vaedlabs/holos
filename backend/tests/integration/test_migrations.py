"""The migrations, the schema and its constraints on a real Postgres (Plan P1.3).

R13 squashed the 22 revisions into one baseline before any deployed database existed; the
tests of their old data migrations went with them (the baseline's file says how they were
checked equal)."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

import app.models  # noqa: F401  (registers every table)
from app.database import Base

from .conftest import BACKEND, alembic, reset_schema

BASELINE = "9e2856383f89"
# The newest revision: the baseline until R17 added the first one after it
HEAD = ScriptDirectory(str(BACKEND / "alembic")).get_current_head()


@pytest.fixture
def fresh(engine):
    """An empty schema; afterwards the database is left at head for other tests."""
    reset_schema(engine)
    yield engine
    reset_schema(engine)
    alembic("upgrade", "head")


def _tables(engine) -> set[str]:
    return set(inspect(engine).get_table_names()) - {"alembic_version"}


def _version(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar()


def test_an_empty_database_builds_to_the_models(fresh):
    alembic("upgrade", "head")
    assert _tables(fresh) == set(Base.metadata.tables)
    assert _version(fresh) == HEAD


def test_the_baseline_is_the_only_revision_without_a_parent():
    """A second revision without a parent would be a second history: Alembic would see two
    heads and `upgrade head` would stop."""
    script = ScriptDirectory(str(BACKEND / "alembic"))
    roots = [r.revision for r in script.walk_revisions() if r.down_revision is None]
    assert roots == [BASELINE]
    assert len(script.get_heads()) == 1


def test_the_baseline_refuses_to_be_downgraded(fresh):
    """Undoing the baseline would drop every table (owner, Part E #81 (8)): it refuses, and
    the database is left as it was, the revisions after the baseline included."""
    alembic("upgrade", "head")
    with fresh.begin() as conn:
        conn.execute(text("INSERT INTO users (id, email, username, password_hash) "
                          "VALUES (1, 'a@x.io', 'a', 'h')"))
    with pytest.raises(RuntimeError, match="can't be downgraded"):
        alembic("downgrade", "base")
    assert _tables(fresh) == set(Base.metadata.tables)
    assert _version(fresh) == HEAD
    columns = {c["name"] for c in inspect(fresh).get_columns("conversation_messages")}
    assert "for_models" in columns  # R17's revision, not undone either
    with fresh.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM users")).scalar() == 1


def test_schema_matches_models(migrated):
    """Types and server defaults too: a lost default only shows when a row leaves it out."""
    opts = {"compare_type": True, "compare_server_default": True}
    with migrated.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts=opts), Base.metadata)
    assert diff == []


def test_check_constraints_match_models(migrated):
    """Alembic doesn't compare CHECK constraints, so a dropped one would pass the test above."""
    insp = inspect(migrated)
    in_db = {(t, c["name"]) for t in insp.get_table_names()
             for c in insp.get_check_constraints(t)}
    in_models = {(t.name, c.name) for t in Base.metadata.tables.values()
                 for c in t.constraints if isinstance(c, sa.CheckConstraint)}
    assert in_models  # the models name some
    assert in_db == in_models


def test_every_user_foreign_key_cascades(migrated):
    insp = inspect(migrated)
    found = 0
    for table in insp.get_table_names():
        for fk in insp.get_foreign_keys(table):
            if fk["referred_table"] == "users":
                found += 1
                assert fk["options"].get("ondelete") == "CASCADE", f"{table}.{fk['name']}"
    assert found >= 13


def test_duplicate_client_request_id_rejected(clean):
    request_id = uuid.uuid4()
    with clean.begin() as conn:
        conn.execute(text(
            "INSERT INTO users (id, email, username, password_hash) VALUES (1, 'a@x.io', 'a', 'h')"
        ))
        insert = text(
            "INSERT INTO conversation_messages (user_id, role, content, client_request_id) "
            "VALUES (1, 'user', 'hi', :rid)"
        )
        conn.execute(insert, {"rid": request_id})
        conn.execute(insert, {"rid": None})
        conn.execute(insert, {"rid": None})  # old rows without an id are fine
    with pytest.raises(IntegrityError, match="uq_conversation_user_request"):
        with clean.begin() as conn:
            conn.execute(insert, {"rid": request_id})


# --- Deleting a user cascades to every table with a user_id ---

# Values that satisfy check constraints
CHECKED = {
    ("sessions", "mode"): "account",
    ("spend", "period"): "day",
    ("pending_writes", "kind"): "workout",
    ("pending_writes", "status"): "pending",
}


def _value(table: sa.Table, column: sa.Column, user_id: int):
    if (table.name, column.name) in CHECKED:
        return CHECKED[(table.name, column.name)]
    if any(fk.column.table.name == "users" for fk in column.foreign_keys):
        return user_id
    kind = column.type
    if isinstance(kind, sa.Uuid):
        return uuid.uuid4()
    if isinstance(kind, sa.DateTime):
        return datetime.now(UTC)
    if isinstance(kind, sa.Date):
        return date.today()
    if isinstance(kind, sa.Boolean):
        return True
    if isinstance(kind, sa.JSON):
        return {}
    if isinstance(kind, sa.ARRAY):
        return [f"{table.name}-{column.name}"]
    if isinstance(kind, sa.Numeric) and not isinstance(kind, sa.Float):
        return Decimal("0")
    if isinstance(kind, sa.Float):
        return 0.0
    if isinstance(kind, sa.Integer):
        return user_id
    if isinstance(kind, sa.String | sa.Text):
        value = f"{table.name}-{column.name}-{user_id}"
        return value[: kind.length] if getattr(kind, "length", None) else value
    raise AssertionError(f"no sample value for {table.name}.{column.name} ({kind})")


def _user_tables() -> list[sa.Table]:
    return [
        t for t in Base.metadata.sorted_tables
        if any(fk.column.table.name == "users" for fk in t.foreign_keys)
    ]


def _user_columns(table: sa.Table) -> list[sa.Column]:
    return [
        c for c in table.columns
        if any(fk.column.table.name == "users" for fk in c.foreign_keys)
    ]


def test_deleting_a_user_cascades_everywhere(clean):
    tables = _user_tables()
    assert len(tables) >= 13  # 7 existing tables + the C.11 tables with a user link
    with clean.begin() as conn:
        for uid in (1, 2):
            conn.execute(sa.insert(Base.metadata.tables["users"]).values(
                id=uid, email=f"u{uid}@x.io", username=f"u{uid}", password_hash="h"))
        for table in tables:
            for uid in (1, 2):
                row = {
                    c.name: _value(table, c, uid)
                    for c in table.columns
                    if not (c.autoincrement is True and c.primary_key)
                    and (c.server_default is None or c.foreign_keys)
                    and not (c.nullable and not c.foreign_keys and not c.primary_key)
                }
                conn.execute(sa.insert(table).values(**row))

    with clean.begin() as conn:
        conn.execute(text("DELETE FROM users WHERE id = 1"))

    with clean.connect() as conn:
        for table in tables:
            for column in _user_columns(table):
                left = conn.execute(
                    sa.select(sa.func.count()).select_from(table).where(column == 1)
                ).scalar()
                other = conn.execute(
                    sa.select(sa.func.count()).select_from(table).where(column == 2)
                ).scalar()
                assert left == 0, f"{table.name}.{column.name}: rows left for the deleted user"
                assert other == 1, f"{table.name}.{column.name}: the other user's row was lost"


def test_a_crisis_turn_column_defaults_to_readable_by_the_models(fresh):
    """R17 (E085): every message written before it, or without saying, stays in what the
    models read; its downgrade removes only that column."""
    alembic("upgrade", BASELINE)
    with fresh.begin() as conn:
        conn.execute(text("INSERT INTO users (id, email, username, password_hash) "
                          "VALUES (1, 'a@x.io', 'a', 'h')"))
        conn.execute(text("INSERT INTO conversation_messages (user_id, role, content) "
                          "VALUES (1, 'user', 'before R17')"))
    alembic("upgrade", "head")
    with fresh.connect() as conn:
        assert conn.execute(text("SELECT for_models FROM conversation_messages")).scalar()
    alembic("downgrade", BASELINE)
    columns = {c["name"] for c in inspect(fresh).get_columns("conversation_messages")}
    assert "for_models" not in columns
    with fresh.connect() as conn:
        assert conn.execute(text("SELECT content FROM conversation_messages")).scalar() == (
            "before R17")
