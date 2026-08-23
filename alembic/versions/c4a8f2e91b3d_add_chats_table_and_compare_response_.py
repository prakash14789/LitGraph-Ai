"""add chats table and compare response columns to query_log

Revision ID: c4a8f2e91b3d
Revises: a169df55ae6f
Create Date: 2026-08-23 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c4a8f2e91b3d"
down_revision: Union[str, None] = "a169df55ae6f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "chats",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("collection_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("messages", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.add_column("query_log", sa.Column("graphrag_response", postgresql.JSONB(), nullable=True))
    op.add_column("query_log", sa.Column("vanilla_response", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("query_log", "vanilla_response")
    op.drop_column("query_log", "graphrag_response")
    op.drop_table("chats")
