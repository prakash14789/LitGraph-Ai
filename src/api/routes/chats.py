"""GET/PUT/DELETE /chats — server-side mirror of chatStore.ts's chats
(src/models/chat.py's own docstring has the full write-through-mirror
design: localStorage stays the UI's read source, this exists so history
survives a cleared browser and "delete" frees real Postgres storage).

PUT is an upsert keyed by the frontend-generated id (crypto.randomUUID())
rather than a separate POST — chatStore.ts calls this after every message
exchange, and "create if missing, replace if present" is exactly what it
needs without having to know which case it's in."""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies import get_db
from src.api.schemas.chat import ChatResponse, ChatUpsertRequest
from src.models.chat import Chat

router = APIRouter()


@router.get("/chats", response_model=list[ChatResponse])
async def list_chats(
    collection_id: uuid.UUID | None = None, db: AsyncSession = Depends(get_db)
) -> list[ChatResponse]:
    query = select(Chat).order_by(Chat.updated_at.desc())
    if collection_id is not None:
        query = query.where(Chat.collection_id == collection_id)
    result = await db.execute(query)
    return list(result.scalars().all())


@router.put("/chats/{chat_id}", response_model=ChatResponse)
async def upsert_chat(
    chat_id: uuid.UUID, request: ChatUpsertRequest, db: AsyncSession = Depends(get_db)
) -> ChatResponse:
    chat = await db.get(Chat, chat_id)
    if chat is None:
        chat = Chat(id=chat_id)
        db.add(chat)
    chat.title = request.title
    chat.messages = request.messages
    chat.collection_id = request.collection_id
    chat.updated_at = datetime.now(UTC)
    await db.flush()
    return chat


@router.delete("/chats/{chat_id}", status_code=204)
async def delete_chat(chat_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> None:
    chat = await db.get(Chat, chat_id)
    if chat is None:
        raise HTTPException(404, "chat not found")
    await db.delete(chat)
