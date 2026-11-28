"""An account (C.6, C.18): its sign-in, its consent, and the rows that are its own, each
deleted with it by the database (`ON DELETE CASCADE`; `passive_deletes` leaves that to Postgres
rather than loading every row first)."""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func, true

from app.database import Base

if TYPE_CHECKING:
    from app.models.conversation_message import ConversationMessage
    from app.models.medical_history import MedicalHistory
    from app.models.mental_fitness_log import MentalFitnessLog
    from app.models.nutrition_log import NutritionLog
    from app.models.user_preferences import UserPreferences
    from app.models.workout_log import WorkoutLog


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    email: Mapped[str] = mapped_column(String, unique=True, index=True)
    username: Mapped[str] = mapped_column(String, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String)  # bcrypt (C.18); never the password
    # An inactive account can't sign in; its data stays
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                        server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                        onupdate=func.now())
    # The terms accepted with the invite, and when (C.18)
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consent_version: Mapped[str | None] = mapped_column(String(32))

    medical_history: Mapped["MedicalHistory | None"] = relationship(
        back_populates="user", uselist=False, passive_deletes=True)
    user_preferences: Mapped["UserPreferences | None"] = relationship(
        back_populates="user", uselist=False, passive_deletes=True)
    workout_logs: Mapped[list["WorkoutLog"]] = relationship(back_populates="user",
                                                            passive_deletes=True)
    nutrition_logs: Mapped[list["NutritionLog"]] = relationship(back_populates="user",
                                                                passive_deletes=True)
    mental_fitness_logs: Mapped[list["MentalFitnessLog"]] = relationship(back_populates="user",
                                                                         passive_deletes=True)
    conversation_messages: Mapped[list["ConversationMessage"]] = relationship(
        back_populates="user", passive_deletes=True)
