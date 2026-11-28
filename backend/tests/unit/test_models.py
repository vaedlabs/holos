"""The models' Python-side settings, which the database schema doesn't show, so neither
`alembic check` nor test_schema_matches_models can catch a change to them (R10h; each found by
a planted change that the rest of the suite let through)."""

from sqlalchemy import inspect

from app.models import (
    ConversationMessage,
    MedicalHistory,
    MentalFitnessLog,
    NutritionLog,
    User,
    UserPreferences,
    WorkoutLog,
)

LOGS = (WorkoutLog, NutritionLog, MentalFitnessLog)
OWNED = (MedicalHistory, UserPreferences, WorkoutLog, NutritionLog, MentalFitnessLog,
         ConversationMessage)


def test_a_logs_warnings_none_is_json_null_but_a_messages_display_none_is_sql_null():
    """The stored rows have these shapes (some warnings are JSON null): a change would split
    them in two."""
    for model in LOGS:
        assert model.__table__.c.warnings.type.none_as_null is False, model.__name__
    assert ConversationMessage.__table__.c.display.type.none_as_null is True


def test_a_new_user_is_written_active_by_the_app_itself():
    """The insert carries is_active=True, so the saved object has it without a re-read; the
    database's own default covers rows written outside the app."""
    assert User.__table__.c.is_active.default.arg is True
    assert User.__table__.c.is_active.server_default is not None


def test_deleting_a_user_leaves_its_rows_to_the_database_cascade():
    """Without passive_deletes the ORM would load each row and null its user_id, which can't be
    null: the database's ON DELETE CASCADE does the work instead."""
    for rel in inspect(User).relationships:
        assert rel.passive_deletes is True, rel.key
    for model in OWNED:
        (fk,) = model.__table__.c.user_id.foreign_keys
        assert fk.ondelete == "CASCADE", model.__name__


def test_every_updated_at_is_set_on_update():
    for model in (User, MedicalHistory, UserPreferences, *LOGS):
        assert model.__table__.c.updated_at.onupdate is not None, model.__name__
