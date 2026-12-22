"""Bulk screening of EU project results in health, with Result Cards (T41)

Revision ID: 0033_screening
Revises: 0032_epo_search
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0033_screening"
down_revision: Union[str, None] = "0032_epo_search"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "screening_record",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.String(32), nullable=False, unique=True),
        sa.Column("programme", sa.String(16), nullable=False),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("acronym", sa.String(128), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("objective", sa.Text(), nullable=False),
        sa.Column("topic", sa.String(200), nullable=False),
        sa.Column("topic_title", sa.Text(), nullable=False),
        sa.Column("scheme", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("fields", postgresql.JSONB(), nullable=False),
        sa.Column("partners", postgresql.JSONB(), nullable=False),
        sa.Column("countries", postgresql.JSONB(), nullable=False),
        sa.Column("outputs", postgresql.JSONB(), nullable=False),
        sa.Column("set_aside", postgresql.JSONB(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("summary_url", sa.Text(), nullable=True),
        sa.Column("summary_read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("card", postgresql.JSONB(), nullable=False),
        sa.Column("result_type", sa.String(32), nullable=True),
        sa.Column("clinical_level", sa.Integer(), nullable=False),
        sa.Column("synthetic", sa.Boolean(), nullable=False),
        sa.Column("loaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("triage", sa.String(16), nullable=True),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("route", sa.String(32), nullable=True),
        sa.Column("next_action", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("link", sa.Text(), nullable=True),
        sa.Column("person_type", sa.String(32), nullable=True),
        sa.Column("person_level", sa.Integer(), nullable=True),
        sa.Column("engine_at_review", postgresql.JSONB(), nullable=True),
        sa.Column("reviewed_by", sa.String(128), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("audit_batch", sa.String(16), nullable=True),
        sa.Column("history", postgresql.JSONB(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("asset.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_screening_record_triage", "screening_record", ["triage"])
    op.create_index("ix_screening_record_end", "screening_record", ["end_date"])
    op.create_table(
        "screening_load",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("by", sa.String(128), nullable=False),
        sa.Column("counts", postgresql.JSONB(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("screening_load")
    op.drop_table("screening_record")
