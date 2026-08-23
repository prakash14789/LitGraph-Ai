"""Schemas for the server-side chat mirror (src/models/chat.py). `messages`
stays `list[dict]` — opaque JSONB the backend stores/returns whole, never
reads into, so there's no ChatMessage-shaped Pydantic model to keep in sync
with the frontend's own TS type for no validation benefit."""

import uuid
from datetime import datetime

from pydantic import BaseModel


class ChatUpsertRequest(BaseModel):
    title: str
    messages: list[dict]
    collection_id: uuid.UUID | None = None


class ChatResponse(BaseModel):
    id: uuid.UUID
    collection_id: uuid.UUID | None
    title: str
    messages: list[dict]
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
