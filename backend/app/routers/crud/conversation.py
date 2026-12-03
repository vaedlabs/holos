"""The account's chat history and its photos. The chat stream saves both (P4.7); a
photo arrives with its message.

    GET    /conversation/messages?before=&limit= → a page of the history (C.21)
    GET    /conversation/images/{name}          → one of the account's photos
    DELETE /conversation/messages               → the history and its photos

The image read and the clear are async: they wait on the image store, not on the sync
pool. The clear removes messages and queues their photos (deletion_queue, C.18) in one
transaction, then deletes the photos; any left are the job's.
"""

import logging
import re

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import ValidationError
from sqlalchemy import delete, select, tuple_
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app.agents.schemas import DISPLAY, HistoryMessage, HistoryPage
from app.config.limits import HISTORY_PAGE, HISTORY_PAGE_MAX
from app.dependencies import (
    get_current_user,
    get_database,
    get_db_sessions,
    get_engine,
    get_image_store,
    get_principal,
)
from app.models.conversation_message import ConversationMessage
from app.models.user import User
from app.orchestration.principal import Principal
from app.routers.errors import ApiError
from app.storage.deletion import delete_queued, queue_deletions
from app.storage.images import ImageStore, user_prefix

log = logging.getLogger(__name__)

router = APIRouter(prefix="/conversation", tags=["conversation"])

IMAGE_FILENAME = re.compile(r"\d+_[0-9a-f]{8}\.jpg")  # images/{id}_{8 hex}.jpg, before P4.9
IMAGE_NAME = re.compile(r"[0-9a-f]{32}\.jpg")  # users/{id}/{uuid hex}.jpg (P4.9)


@router.get("/messages", response_model=HistoryPage)
def get_conversation_history(
    before: int | None = Query(default=None, ge=1),
    limit: int = Query(default=HISTORY_PAGE, ge=1, le=HISTORY_PAGE_MAX),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_database),
) -> HistoryPage:
    """The messages just older than `before`, or the newest, oldest first (C.21). In
    time order, so an imported turn sits at its own time."""
    mine = ConversationMessage.user_id == current_user.id
    at = tuple_(ConversationMessage.created_at, ConversationMessage.id)
    query = select(ConversationMessage).where(mine)
    if before is not None:
        edge = db.execute(select(ConversationMessage.created_at, ConversationMessage.id)
                          .where(mine, ConversationMessage.id == before)).one_or_none()
        if edge is None:
            raise ApiError(404, "not_found", "There is no such message.")
        query = query.where(at < tuple_(edge.created_at, edge.id))
    rows = list(db.scalars(query.order_by(ConversationMessage.created_at.desc(),
                                          ConversationMessage.id.desc()).limit(limit + 1)))
    page = rows[:limit][::-1]
    return HistoryPage(messages=[_message(r) for r in page],
                       before=page[0].id if len(rows) > limit else None)


def _message(row: ConversationMessage) -> HistoryMessage:
    return HistoryMessage(id=row.id, role=row.role, text=row.content,
                          agents=row.agents or None, display=_display(row),
                          photo=_photo(row.image_path),
                          photo_deleted=row.photo_deleted_at is not None, at=row.created_at,
                          client_request_id=row.client_request_id if row.role == "user"
                          else None)


def _display(row: ConversationMessage) -> list | None:
    """What the person saw; one that no longer validates shows as the text (C.21)."""
    if row.display is None:
        return None
    try:
        return DISPLAY.validate_python(row.display)
    except ValidationError:
        log.warning("history display no longer valid: message=%s", row.id)
        return None


def _photo(key: str | None) -> str | None:
    name = (key or "").rsplit("/", 1)[-1]
    if IMAGE_NAME.fullmatch(name) or IMAGE_FILENAME.fullmatch(name):
        return f"/conversation/images/{name}"
    return None


@router.get("/images/{name}")
async def get_image(
    name: str,
    principal: Principal = Depends(get_principal),
    images: ImageStore = Depends(get_image_store),
) -> Response:
    """One of the signed-in account's images (C.8). The key is built from the session's
    user, never from the request, so another account's image looks like no image
    (404, not 403). Names: "{32 hex}.jpg" (users/{id}/…), or "{id}_{8 hex}.jpg" for
    images saved before P4.9."""
    key = _image_key(principal.user_id, name)
    data = await images.get(key) if key else None
    if data is None:
        raise ApiError(404, "not_found", "There is no such image.")
    return Response(data, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


def _image_key(user_id: int | None, name: str) -> str | None:
    if user_id is None:
        return None
    if IMAGE_NAME.fullmatch(name):
        return f"{user_prefix(user_id)}{name}"
    if IMAGE_FILENAME.fullmatch(name) and name.startswith(f"{user_id}_"):
        return f"images/{name}"
    return None


@router.delete("/messages", status_code=status.HTTP_204_NO_CONTENT)
async def clear_conversation_history(
    current_user: User = Depends(get_current_user),
    sessions: async_sessionmaker[AsyncSession] = Depends(get_db_sessions),
    engine: AsyncEngine = Depends(get_engine),
    images: ImageStore = Depends(get_image_store),
) -> None:
    mine = ConversationMessage.user_id == current_user.id
    async with sessions() as session, session.begin():
        keys = [key for key in await session.scalars(
            delete(ConversationMessage).where(mine).returning(ConversationMessage.image_path))
            if key is not None]
        ids = await queue_deletions(session, keys)
    # After the commit, like account deletion (C.18): what isn't deleted now is the job's
    await delete_queued(engine, images, ids)
