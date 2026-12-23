"""Map of candidate results of the EU projects, all clusters (T43)

Revision ID: 0035_results_map
Revises: 0034_screening_listings
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0035_results_map"
down_revision: Union[str, None] = "0034_screening_listings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("screening_record", sa.Column("cluster", sa.String(8), nullable=False, server_default=""))
    op.add_column("screening_record", sa.Column("health_link", sa.String(16), nullable=False, server_default="none"))
    op.add_column("screening_record", sa.Column("summary_checked_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "screening_result",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("record_id", sa.Uuid(), sa.ForeignKey("screening_record.id", ondelete="CASCADE"), nullable=False),
        sa.Column("key", sa.String(32), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("also", postgresql.JSONB(), nullable=False),
        sa.Column("maturity", postgresql.JSONB(), nullable=False),
        sa.Column("current", sa.Boolean(), nullable=False),
        sa.Column("sample", sa.Boolean(), nullable=False),
        sa.Column("verdict", sa.String(8), nullable=True),
        sa.Column("reason", sa.String(16), nullable=True),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.String(128), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("record_id", "key", name="uq_screening_result_key"),
    )
    op.create_index("ix_screening_result_kind", "screening_result", ["kind"])
    op.create_index("ix_screening_result_verdict", "screening_result", ["verdict"])


def downgrade() -> None:
    op.drop_table("screening_result")
    op.drop_column("screening_record", "summary_checked_at")
    op.drop_column("screening_record", "health_link")
    op.drop_column("screening_record", "cluster")
