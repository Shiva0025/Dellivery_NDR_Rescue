"""outbox unique per (ndr, kind); conversations may repeat per NDR; engine state columns

Day 1 review fixes:
- outbox_writes.ndr_id was unique, so an opt-out could not be written after an outcome. Now unique
  per (ndr_id, kind) with kind in {outcome, optout}; a version column tracks key bumps after a 4xx.
- conversations.ndr_id was unique, so a second eval start on the same AWB crashed. Now indexed only.
- conversations gain unclear_count and state_data (engine working memory).
- opt_outs.phone_hash becomes subject_hash plus scope (phone or shipment).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-22
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# SQLite reflects the unnamed unique constraints from 0001 without names. A naming convention lets
# batch mode name them so they can be dropped. Postgres generated "<table>_<column>_key" names itself.
_SQLITE_NC = {"uq": "uq_%(table_name)s_%(column_0_name)s"}


def _names() -> tuple[dict, str, str]:
    if op.get_bind().dialect.name == "sqlite":
        return _SQLITE_NC, "uq_conversations_ndr_id", "uq_outbox_writes_ndr_id"
    return {}, "conversations_ndr_id_key", "outbox_writes_ndr_id_key"


def upgrade() -> None:
    nc, conv_uq, outbox_uq = _names()
    with op.batch_alter_table("conversations", naming_convention=nc) as b:
        b.drop_constraint(conv_uq, type_="unique")
        b.create_index("ix_conversations_ndr_id", ["ndr_id"], unique=False)
        b.add_column(sa.Column("unclear_count", sa.Integer(), nullable=False, server_default="0"))
        b.add_column(sa.Column("state_data", sa.JSON(), nullable=True))

    with op.batch_alter_table("outbox_writes", naming_convention=nc) as b:
        b.drop_constraint(outbox_uq, type_="unique")
        b.add_column(sa.Column("kind", sa.String(length=16), nullable=False, server_default="outcome"))
        b.add_column(sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
        b.create_index("ix_outbox_writes_ndr_id", ["ndr_id"], unique=False)
        b.create_unique_constraint("uq_outbox_ndr_kind", ["ndr_id", "kind"])

    with op.batch_alter_table("opt_outs") as b:
        b.alter_column("phone_hash", new_column_name="subject_hash", existing_type=sa.String(length=64))
        b.add_column(sa.Column("scope", sa.String(length=16), nullable=False, server_default="phone"))


def downgrade() -> None:
    with op.batch_alter_table("opt_outs") as b:
        b.drop_column("scope")
        b.alter_column("subject_hash", new_column_name="phone_hash", existing_type=sa.String(length=64))

    with op.batch_alter_table("outbox_writes") as b:
        b.drop_constraint("uq_outbox_ndr_kind", type_="unique")
        b.drop_index("ix_outbox_writes_ndr_id")
        b.drop_column("version")
        b.drop_column("kind")
        b.create_unique_constraint("outbox_writes_ndr_id_key", ["ndr_id"])

    with op.batch_alter_table("conversations") as b:
        b.drop_column("state_data")
        b.drop_column("unclear_count")
        b.drop_index("ix_conversations_ndr_id")
        b.create_unique_constraint("conversations_ndr_id_key", ["ndr_id"])
