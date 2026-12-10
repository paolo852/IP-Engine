"""five-step workflow: stage, stage events, screening checks, park records

Revision ID: 0014_workflow
Revises: 0013_diagnosis_validation
Create Date: 2026-12-10
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0014_workflow"
down_revision: Union[str, None] = "0013_diagnosis_validation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _asset_fk():
    return sa.ForeignKeyConstraint(["asset_id"], ["asset.id"], ondelete="CASCADE")


def upgrade() -> None:
    op.create_table(
        "asset_stage",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("wave", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        _asset_fk(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("asset_id", name="uq_asset_stage_asset"),
    )
    op.create_table(
        "stage_event",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("from_stage", sa.String(length=32), nullable=True),
        sa.Column("to_stage", sa.String(length=32), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        _asset_fk(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_stage_event_asset", "stage_event", ["asset_id"])
    op.create_table(
        "screening_check",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("dormancy_status", sa.String(length=32), nullable=False),
        sa.Column("rights_status", sa.String(length=32), nullable=False),
        sa.Column("know_how_holder", sa.String(length=256), nullable=True),
        sa.Column("inactivity_reason", sa.String(length=64), nullable=False),
        sa.Column("reason_source", sa.String(length=32), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("checked_by", sa.String(length=128), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        _asset_fk(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_screening_check_asset", "screening_check", ["asset_id"])
    op.create_table(
        "park_record",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=True),
        sa.Column("condition", sa.Text(), nullable=True),
        sa.Column("review_date", sa.Date(), nullable=True),
        sa.Column("watch_until", sa.Date(), nullable=True),
        sa.Column("owner", sa.String(length=128), nullable=True),
        sa.Column("approved_by", sa.String(length=128), nullable=True),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        _asset_fk(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_park_record_asset", "park_record", ["asset_id"])


def downgrade() -> None:
    op.drop_index("ix_park_record_asset", table_name="park_record")
    op.drop_table("park_record")
    op.drop_index("ix_screening_check_asset", table_name="screening_check")
    op.drop_table("screening_check")
    op.drop_index("ix_stage_event_asset", table_name="stage_event")
    op.drop_table("stage_event")
    op.drop_table("asset_stage")
