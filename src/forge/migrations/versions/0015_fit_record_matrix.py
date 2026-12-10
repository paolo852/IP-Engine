"""fit record, routing matrix (readiness x vehicle), committee path

Revision ID: 0015_fit_record_matrix
Revises: 0014_workflow
Create Date: 2026-12-10
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0015_fit_record_matrix"
down_revision: Union[str, None] = "0014_workflow"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FIT_COLUMNS = [
    sa.Column("adopter_role", sa.String(length=32), nullable=True),
    sa.Column("interviewee_role", sa.String(length=128), nullable=True),
    sa.Column("interview_date", sa.Date(), nullable=True),
    sa.Column("problem", sa.Text(), nullable=True),
    sa.Column("current_alternative", sa.Text(), nullable=True),
    sa.Column("consequence", sa.Text(), nullable=True),
    sa.Column("performance_required", sa.Text(), nullable=True),
    sa.Column("decision_maker", sa.String(length=256), nullable=True),
    sa.Column("why_asset_fits", sa.Text(), nullable=True),
    sa.Column("technical_gaps", sa.Text(), nullable=True),
    sa.Column("company_confirmed", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("can_trial", sa.Boolean(), nullable=True),
    sa.Column("can_buy", sa.Boolean(), nullable=True),
    sa.Column("can_license", sa.Boolean(), nullable=True),
]
_DECISION_COLUMNS = [
    sa.Column("path", sa.String(length=32), nullable=True),
    sa.Column("readiness", sa.String(length=16), nullable=True),
    sa.Column("vehicle", sa.String(length=16), nullable=True),
    sa.Column("sprint_lead", sa.String(length=128), nullable=True),
    sa.Column("engine_path", sa.String(length=32), nullable=True),
]
_OLD_ENUMS = ("route_type", "trl_axis", "need_axis", "routing_status")


def _new_routing_table() -> None:
    op.create_table(
        "asset_routing",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("vehicle", sa.String(length=16), nullable=True),
        sa.Column("readiness", sa.String(length=16), nullable=True),
        sa.Column("suggested_path", sa.String(length=32), nullable=True),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["asset_id"], ["asset.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("asset_id", name="uq_asset_routing_asset"),
    )


def upgrade() -> None:
    for col in _FIT_COLUMNS:
        op.add_column("need_validation", col)
    op.alter_column("need_validation", "company_confirmed", server_default=None)
    for col in _DECISION_COLUMNS:
        op.add_column("committee_decision", col)
    # asset_routing is a derived, recomputable suggestion: replace it with the
    # readiness x vehicle schema (no data worth migrating).
    op.drop_table("asset_routing")
    for name in _OLD_ENUMS:
        op.execute(f"DROP TYPE IF EXISTS {name}")
    _new_routing_table()


def downgrade() -> None:
    op.drop_table("asset_routing")
    routing_status = postgresql.ENUM("pending", "ready", name="routing_status")
    need_axis = postgresql.ENUM("customer", "producer", "none", name="need_axis")
    trl_axis = postgresql.ENUM("high", "low", name="trl_axis")
    route_type = postgresql.ENUM("venture", "licensing", "maturation", "option", "park", name="route_type")
    op.create_table(
        "asset_routing",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("status", routing_status, nullable=False),
        sa.Column("need_axis", need_axis, nullable=True),
        sa.Column("trl_axis", trl_axis, nullable=True),
        sa.Column("suggested_route", route_type, nullable=True),
        sa.Column("committee_decision", sa.String(length=32), nullable=True),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["asset_id"], ["asset.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("asset_id", name="uq_asset_routing_asset"),
    )
    for col in reversed(_DECISION_COLUMNS):
        op.drop_column("committee_decision", col.name)
    for col in reversed(_FIT_COLUMNS):
        op.drop_column("need_validation", col.name)
