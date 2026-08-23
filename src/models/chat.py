"""Server-side mirror of a frontend Chat (see frontend/src/store/chatStore.ts).

Postgres is a write-through mirror here, not the app's read source —
localStorage stays what the UI actually renders from (zero risk to the
multi-chat feature it backs, works offline, no new loading states). This
table exists so a chat survives a cleared browser and so "delete" means
something real (frees actual Postgres storage), not just local UI state.
`messages` is stored opaque (JSONB) — the backend never reads into it, only
stores/returns it whole, so there's no Pydantic sub-schema mirroring
ChatMessage's TS shape to keep in sync for no validation benefit."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base


class Chat(Base):
    __tablename__ = "chats"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    # Nullable, no FK constraint - mirrors chatStore.ts's folderKey, which is
    # "__all__" (no collection) as often as a real collection id; same
    # unscoped-nullable pattern query_log itself already uses throughout.
    collection_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    title: Mapped[str] = mapped_column(Text, nullable=False)
    messages: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Set explicitly in Python (chats.py's route), not a DB-side onupdate -
    # live finding: onupdate=func.now() expires the attribute post-flush,
    # and reading it during response serialization (outside an awaited
    # context) then needs an unawaited DB round-trip -> MissingGreenlet.
    # Matches this codebase's existing convention elsewhere (e.g.
    # pipeline.py's job.started_at = datetime.now(UTC)) anyway.
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
