"""conversations.last_bot_at and last_customer_at, for the reminder and no-reply handoff scheduler

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-22
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("conversations") as b:
        b.add_column(sa.Column("last_bot_at", sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column("last_customer_at", sa.DateTime(timezone=True), nullable=True))
        b.create_index("ix_conversations_last_bot_at", ["last_bot_at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("conversations") as b:
        b.drop_index("ix_conversations_last_bot_at")
        b.drop_column("last_customer_at")
        b.drop_column("last_bot_at")
