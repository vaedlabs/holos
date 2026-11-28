"""The account's preferences (C.8): goals, activity level, exercise types, dietary
restrictions, lifestyle, age and gender.

    GET  /preferences   → the saved preferences, or 404 before the first save
    POST /preferences   → create or update; only the fields sent change
"""

import logging

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.dependencies import get_current_user, get_database
from app.models.user import User
from app.models.user_preferences import UserPreferences
from app.observability.terms import count_saved
from app.routers.crud.schemas.preferences import UserPreferencesCreate, UserPreferencesResponse
from app.routers.errors import ApiError

log = logging.getLogger(__name__)

router = APIRouter(prefix="/preferences", tags=["preferences"])

FIELDS = ("goals", "exercise_types", "activity_level", "location", "dietary_restrictions",
          "age", "gender", "lifestyle")


@router.get("", response_model=UserPreferencesResponse)
def get_user_preferences_endpoint(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_database),
):
    preferences = _preferences(current_user.id, db)
    if preferences is None:
        raise ApiError(404, "not_found", "There are no preferences yet.")
    return preferences


@router.post("", response_model=UserPreferencesResponse, status_code=status.HTTP_200_OK)
def create_or_update_user_preferences(
    preferences_data: UserPreferencesCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_database),
):
    old = _preferences(current_user.id, db)
    before = getattr(old, "dietary_restrictions", None)
    preferences = _save(current_user.id, preferences_data.model_dump(exclude_none=True), db)
    try:  # new unresolved phrases, for the catalogue review (P4.10); never fails the save
        count_saved(db, "dietary_restrictions", before, preferences.dietary_restrictions)
        db.commit()
    except Exception:
        db.rollback()
        log.warning("unresolved terms not counted", exc_info=True)
    return preferences


def _preferences(user_id: int, db: Session) -> UserPreferences | None:
    return db.scalar(select(UserPreferences).where(UserPreferences.user_id == user_id))


def _save(user_id: int, data: dict, db: Session) -> UserPreferences:
    """Only the fields sent change; the first save creates the record."""
    preferences = _preferences(user_id, db)
    if preferences is None:
        preferences = UserPreferences(user_id=user_id, **{f: data.get(f) for f in FIELDS})
        db.add(preferences)
    else:
        for field in FIELDS:
            if field in data:
                setattr(preferences, field, data[field])
    db.commit()
    db.refresh(preferences)
    return preferences
