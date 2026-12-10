"""work queue: snooze, triage dismissal

Revision ID: 0018_worklist
Revises: 0017_renewal_newip_workspace
Create Date: 2026-12-11
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0018_worklist"
down_revision: Union[str, None] = "0017_renewal_newip_workspace"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ws_need", sa.Column("dismissed_reason", sa.Text(), nullable=True))
    op.create_table(
        "snooze",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("item_key", sa.String(length=160), nullable=False),
        sa.Column("person", sa.String(length=128), nullable=False),
        sa.Column("until", sa.Date(), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_snooze_key_person", "snooze", ["item_key", "person"])


def downgrade() -> None:
    op.drop_index("ix_snooze_key_person", table_name="snooze")
    op.drop_table("snooze")
    op.drop_column("ws_need", "dismissed_reason")
