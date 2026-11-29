"""An account's chat history (Plan C.5 History, C.11, C.21; Part E #61).

Each turn is two rows: the person's message (with its photo and the request's
`client_request_id`) and the answer. The answer keeps the models' history text in
`content`, who answered in `agents`, and what the person saw in `display`: the turn's
content events, without their envelope.
"""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.database import Base

if TYPE_CHECKING:
    from app.models.user import User


class ConversationMessage(Base):
    __tablename__ = "conversation_messages"
    __table_args__ = (
        # Idempotency (Plan C.5): the same request can't be stored twice
        UniqueConstraint("user_id", "client_request_id", name="uq_conversation_user_request"),
        Index("idx_conversation_user_created", "user_id", "created_at"),  # history pages
        Index("idx_conversation_user_trace", "user_id", "trace_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String)  # 'user' or 'assistant'
    content: Mapped[str] = mapped_column(Text)
    image_path: Mapped[str | None] = mapped_column(String)  # the person's photo's key (C.8)
    # The coaches who answered, in the order physical, nutrition, mental; null for the
    # person's message and for Holos's own reply
    agents: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    # What the person saw (C.5 History); none is SQL NULL, not JSON null
    display: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(64))  # the answer's request
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                        server_default=func.now())
    # Idempotency key from the chat request (Plan C.5)
    client_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # When the retention task deleted this message's photo (R16): the history says so
    photo_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # False: shown in the person's history but never in what the models read. A crisis turn
    # (R17, E085): the person sees what they sent and the helplines after a reload, and the
    # 30-minute crisis flag, not the history, shapes the replies that follow (C.16)
    for_models: Mapped[bool] = mapped_column(Boolean, server_default=true())

    user: Mapped["User"] = relationship(back_populates="conversation_messages")
