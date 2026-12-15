"""Opportunities with the requirement gap (T27)

Revision ID: 0024_opportunity
Revises: 0023_assessment_item
Create Date: 2026-12-15
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0024_opportunity"
down_revision: Union[str, None] = "0023_assessment_item"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "opportunity",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("asset.id", ondelete="CASCADE"), nullable=False),
        sa.Column("application", sa.Text(), nullable=False),
        sa.Column("fields", postgresql.JSONB(), nullable=False),
        sa.Column("requirement", postgresql.JSONB(), nullable=True),
        sa.Column("inventors_use", postgresql.JSONB(), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("rejected_by", sa.String(length=128), nullable=True),
        sa.Column("rejected_note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(length=128), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_opportunity_asset", "opportunity", ["asset_id"])


def downgrade() -> None:
    op.drop_index("ix_opportunity_asset", table_name="opportunity")
    op.drop_table("opportunity")
