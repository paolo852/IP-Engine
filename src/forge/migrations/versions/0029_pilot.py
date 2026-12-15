"""Retrospective pilot: cases, split, freeze, runs, expert calls (T34)

Revision ID: 0029_pilot
Revises: 0028_user_accounts
Create Date: 2026-12-15
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0029_pilot"
down_revision: Union[str, None] = "0028_user_accounts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "pilot",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("seed", sa.Integer(), nullable=False),
        sa.Column("registration", postgresql.JSONB(), nullable=False),
        sa.Column("frozen_hashes", postgresql.JSONB(), nullable=True),
        sa.Column("frozen_by", sa.String(128), nullable=True),
        sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revealed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "pilot_case",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("pilot_id", sa.Uuid(), sa.ForeignKey("pilot.id", ondelete="CASCADE"), nullable=False),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("asset.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reference", sa.String(200), nullable=False),
        sa.Column("as_of", sa.Date(), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("outcome_date", sa.Date(), nullable=False),
        sa.Column("outcome_source", sa.Text(), nullable=False),
        sa.Column("grp", sa.String(16), nullable=False),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("evaluation_run.id", ondelete="SET NULL"), nullable=True),
        sa.Column("run_error", sa.Text(), nullable=True),
        sa.Column("ran_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expert_recommendation", sa.String(16), nullable=True),
        sa.Column("expert_note", sa.Text(), nullable=True),
        sa.Column("expert_blind", sa.Boolean(), nullable=True),
        sa.Column("expert_by", sa.String(128), nullable=True),
        sa.Column("expert_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("pilot_id", "asset_id", name="uq_pilot_case_asset"),
    )
    op.create_index("ix_pilot_case_pilot", "pilot_case", ["pilot_id"])


def downgrade() -> None:
    op.drop_index("ix_pilot_case_pilot", table_name="pilot_case")
    op.drop_table("pilot_case")
    op.drop_table("pilot")
