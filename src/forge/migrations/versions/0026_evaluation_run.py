"""Evaluation runs "as of" a date, with ledger and manifest (T31)

Revision ID: 0026_evaluation_run
Revises: 0025_company_candidate
Create Date: 2026-12-15
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0026_evaluation_run"
down_revision: Union[str, None] = "0025_company_candidate"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "evaluation_run",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("asset.id", ondelete="CASCADE"), nullable=False),
        sa.Column("as_of", sa.Date(), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=False),
        sa.Column("ledger", postgresql.JSONB(), nullable=False),
        sa.Column("manifest", postgresql.JSONB(), nullable=False),
        sa.Column("leak_check", sa.String(length=16), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_evaluation_run_asset", "evaluation_run", ["asset_id"])


def downgrade() -> None:
    op.drop_index("ix_evaluation_run_asset", table_name="evaluation_run")
    op.drop_table("evaluation_run")
