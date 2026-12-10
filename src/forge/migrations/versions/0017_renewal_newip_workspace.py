"""renewal decisions, new-IP light track, Matching Workspace

Revision ID: 0017_renewal_newip_workspace
Revises: 0016_sprints
Create Date: 2026-12-11
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0017_renewal_newip_workspace"
down_revision: Union[str, None] = "0016_sprints"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSONB = postgresql.JSONB(astext_type=sa.Text())


def _ts(name: str, nullable: bool = False):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.add_column("asset_stage", sa.Column("track", sa.String(length=16), nullable=False,
                                           server_default="stock"))
    op.alter_column("asset_stage", "track", server_default=None)
    op.add_column("asset_stage", sa.Column("trigger", sa.String(length=32), nullable=True))
    op.add_column("asset_stage", sa.Column("owner", sa.String(length=128), nullable=True))
    op.add_column("asset_stage", sa.Column("next_step", sa.Text(), nullable=True))
    op.add_column("asset_stage", sa.Column("deadline", sa.Date(), nullable=True))

    op.create_table(
        "renewal_decision",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("due_on", sa.Date(), nullable=False),
        sa.Column("decision", sa.String(length=32), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=True),
        sa.Column("engine_suggestion", sa.String(length=32), nullable=True),
        sa.Column("evidence", JSONB, nullable=False),
        sa.Column("approved_by", sa.String(length=128), nullable=True),
        sa.Column("decided_by", sa.String(length=128), nullable=False),
        _ts("decided_at"),
        sa.ForeignKeyConstraint(["asset_id"], ["asset.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("asset_id", "due_on", name="uq_renewal_decision_due"),
    )
    op.create_table(
        "filing_decision",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("decision", sa.String(length=32), nullable=False),
        sa.Column("territories", sa.String(length=256), nullable=True),
        sa.Column("scope_note", sa.Text(), nullable=True),
        sa.Column("early_adopters", sa.Text(), nullable=True),
        sa.Column("rationale", sa.Text(), nullable=True),
        sa.Column("decided_by", sa.String(length=128), nullable=False),
        _ts("decided_at"),
        sa.ForeignKeyConstraint(["asset_id"], ["asset.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_filing_decision_asset", "filing_decision", ["asset_id"])

    op.create_table(
        "ws_need",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("problem", sa.Text(), nullable=False),
        sa.Column("company_id", sa.Uuid(), nullable=True),
        sa.Column("company_name", sa.String(length=256), nullable=True),
        sa.Column("sector", sa.String(length=128), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("source_ref", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("terms", JSONB, nullable=False),
        sa.Column("entered_by", sa.String(length=128), nullable=False),
        sa.Column("validated_by", sa.String(length=128), nullable=True),
        _ts("validated_at", True),
        _ts("created_at"),
        sa.ForeignKeyConstraint(["company_id"], ["company.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "ws_capability",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=True),
        sa.Column("group_name", sa.String(length=256), nullable=True),
        sa.Column("owner", sa.String(length=128), nullable=True),
        sa.Column("confidential", sa.Boolean(), nullable=False),
        sa.Column("synthetic", sa.Boolean(), nullable=False),
        sa.Column("terms", JSONB, nullable=False),
        sa.Column("opened_by", sa.String(length=128), nullable=False),
        _ts("created_at"),
        sa.ForeignKeyConstraint(["asset_id"], ["asset.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "ws_match",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("need_id", sa.Uuid(), nullable=False),
        sa.Column("capability_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("direction", sa.Text(), nullable=True),
        sa.Column("archive_reason", sa.Text(), nullable=True),
        sa.Column("proposed_by", sa.String(length=128), nullable=False),
        sa.Column("shared_terms", JSONB, nullable=False),
        _ts("created_at"),
        _ts("updated_at"),
        sa.ForeignKeyConstraint(["need_id"], ["ws_need.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["capability_id"], ["ws_capability.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("need_id", "capability_id", name="uq_ws_match_pair"),
    )
    op.create_table(
        "ws_match_event",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("match_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("from_state", sa.String(length=32), nullable=True),
        sa.Column("to_state", sa.String(length=32), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("actor", sa.String(length=128), nullable=False),
        _ts("at"),
        sa.ForeignKeyConstraint(["match_id"], ["ws_match.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ws_match_event_match", "ws_match_event", ["match_id"])


def downgrade() -> None:
    op.drop_index("ix_ws_match_event_match", table_name="ws_match_event")
    op.drop_table("ws_match_event")
    op.drop_table("ws_match")
    op.drop_table("ws_capability")
    op.drop_table("ws_need")
    op.drop_index("ix_filing_decision_asset", table_name="filing_decision")
    op.drop_table("filing_decision")
    op.drop_table("renewal_decision")
    for col in ("deadline", "next_step", "owner", "trigger", "track"):
        op.drop_column("asset_stage", col)
