"""A logged practice (C.17): written by the chat's write tools once the person confirms, read by
GET /logs/mental-fitness and by the repeat check."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.database import Base

if TYPE_CHECKING:
    from app.models.user import User


class MentalFitnessLog(Base):
    __tablename__ = "mental_fitness_logs"
    # The logs list and the repeat check read one account's entries by date
    __table_args__ = (Index("idx_mental_fitness_log_user_date", "user_id", "activity_date"),)

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    activity_date: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                    server_default=func.now())
    activity_type: Mapped[str | None] = mapped_column(String)  # a practice's catalogue ID
    duration_minutes: Mapped[float | None] = mapped_column(Float)
    notes: Mapped[str | None] = mapped_column(Text)
    # What in the entry conflicted with the profile when it was logged, and whether the person
    # left it out: a list of WriteWarning (C.17, Part E #45); Python's None is stored as JSON null
    warnings: Mapped[Any] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                        server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                        onupdate=func.now())

    user: Mapped["User"] = relationship(back_populates="mental_fitness_logs")
