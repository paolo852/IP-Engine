"""Technology assessment card: quoted function, advantages and limits (T26)

Revision ID: 0023_assessment_item
Revises: 0022_asset_dossier
Create Date: 2026-12-15
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0023_assessment_item"
down_revision: Union[str, None] = "0022_asset_dossier"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "assessment_item",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("asset.id", ondelete="CASCADE"), nullable=False),
        sa.Column("document_id", sa.Uuid(), sa.ForeignKey("asset_document.id", ondelete="CASCADE"),
                  nullable=True),
        sa.Column("section", sa.String(length=16), nullable=False),
        sa.Column("statement", sa.Text(), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("source_ref", sa.String(length=80), nullable=False),
        sa.Column("compared_with", sa.Text(), nullable=True),
        sa.Column("basis", sa.String(length=16), nullable=False),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("rejected_by", sa.String(length=128), nullable=True),
        sa.Column("rejected_note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_assessment_item_asset", "assessment_item", ["asset_id"])


def downgrade() -> None:
    op.drop_index("ix_assessment_item_asset", table_name="assessment_item")
    op.drop_table("assessment_item")
