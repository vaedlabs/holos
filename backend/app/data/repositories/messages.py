import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, delete, select

from app.models import ConversationMessage

from .base import UserScopedRepository


class MessageRepository(UserScopedRepository):
    """The user's conversation history."""

    async def add(
        self,
        role: str,
        content: str,
        agents: Sequence[str] | None = None,
        image_path: str | None = None,
        client_request_id: uuid.UUID | None = None,
        trace_id: str | None = None,
        display: list[dict] | None = None,
        created_at: datetime | None = None,  # an imported turn keeps its time
        for_models: bool = True,  # False: a crisis turn, shown but never sent (E085)
    ) -> ConversationMessage:
        row = ConversationMessage(
            user_id=self._user_id, role=role, content=content, agents=agents,
            image_path=image_path, client_request_id=client_request_id, trace_id=trace_id,
            display=display, for_models=for_models,
        )
        if created_at is not None:
            row.created_at = created_at
        self._session.add(row)
        await self._session.flush()
        return row

    async def recent(self, n: int = 6) -> list[ConversationMessage]:
        """The last `n` messages the models may read, oldest first (prompt order): a crisis
        turn is left out (E085)."""
        rows = await self._session.scalars(
            select(ConversationMessage)
            .where(ConversationMessage.user_id == self._user_id,
                   ConversationMessage.for_models.is_(True))
            .order_by(ConversationMessage.created_at.desc(), ConversationMessage.id.desc())
            .limit(n)
        )
        return list(reversed(list(rows)))

    async def clear(self) -> int:
        result = await self._session.execute(
            delete(ConversationMessage).where(ConversationMessage.user_id == self._user_id)
        )
        # A DELETE's result is a CursorResult, typed as a plain Result
        return cast("CursorResult[Any]", result).rowcount
