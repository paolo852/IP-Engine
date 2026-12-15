"""Usefulness numbers stored with each recalibration run (T32)

Revision ID: 0027_recalibration_usefulness
Revises: 0026_evaluation_run
Create Date: 2026-12-15
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0027_recalibration_usefulness"
down_revision: Union[str, None] = "0026_evaluation_run"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("recalibration_log", sa.Column("usefulness", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("recalibration_log", "usefulness")
