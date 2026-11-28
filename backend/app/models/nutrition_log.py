"""A logged meal (C.17): written by the chat's write tools once the person confirms, read by
GET /logs/nutrition and by the repeat check."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.database import Base

if TYPE_CHECKING:
    from app.models.user import User


class NutritionLog(Base):
    __tablename__ = "nutrition_logs"
    # The logs list and the repeat check read one account's entries by date
    __table_args__ = (Index("idx_nutrition_log_user_date", "user_id", "meal_date"),)

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    meal_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    meal_type: Mapped[str | None] = mapped_column(String)  # breakfast, lunch, dinner, snack
    # JSON text: the foods as logged, and the macros in grams (sent as a list and an object
    # since R9, Part E #74)
    foods: Mapped[str | None] = mapped_column(Text)
    calories: Mapped[float | None] = mapped_column(Float)
    macros: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    # What in the entry conflicted with the profile when it was logged, and whether the person
    # left it out: a list of WriteWarning (C.17, Part E #45); Python's None is stored as JSON null
    warnings: Mapped[Any] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                        server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                        onupdate=func.now())

    user: Mapped["User"] = relationship(back_populates="nutrition_logs")
