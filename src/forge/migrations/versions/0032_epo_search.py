"""EPO search from an IP check: candidates, queries sent, family members (T40)

Revision ID: 0032_epo_search
Revises: 0031_ip_check
Create Date: 2026-12-22
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0032_epo_search"
down_revision: Union[str, None] = "0031_ip_check"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ip_reference", sa.Column("members", postgresql.JSONB(), nullable=False,
                                            server_default=sa.text("'[]'::jsonb")))
    op.add_column("ip_search", sa.Column("auto", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("ip_search", sa.Column("detail", postgresql.JSONB(), nullable=False,
                                         server_default=sa.text("'{}'::jsonb")))
    op.add_column("ip_search", sa.Column("reviewed_by", sa.String(128), nullable=True))
    op.add_column("ip_search", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "ip_candidate",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("case_id", sa.Uuid(), sa.ForeignKey("ip_case.id", ondelete="CASCADE"), nullable=False),
        sa.Column("search_id", sa.Uuid(), sa.ForeignKey("ip_search.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("number", sa.String(64), nullable=False),
        sa.Column("family", sa.String(64), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("applicants", sa.Text(), nullable=True),
        sa.Column("abstract", sa.Text(), nullable=True),
        sa.Column("published_on", sa.Date(), nullable=True),
        sa.Column("effective_on", sa.Date(), nullable=True),
        sa.Column("members", postgresql.JSONB(), nullable=False),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("decided_by", sa.String(128), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_ip_candidate_case_id", "ip_candidate", ["case_id"])


def downgrade() -> None:
    op.drop_table("ip_candidate")
    for col in ("reviewed_at", "reviewed_by", "detail", "auto"):
        op.drop_column("ip_search", col)
    op.drop_column("ip_reference", "members")
