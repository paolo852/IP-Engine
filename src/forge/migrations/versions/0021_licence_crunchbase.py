"""Licence class for Crunchbase rounds read through a scraper (treated as licensed)

Revision ID: 0021_licence_crunchbase
Revises: 0020_tacit_ties
Create Date: 2026-12-11
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0021_licence_crunchbase"
down_revision: Union[str, None] = "0020_tacit_ties"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE licence ADD VALUE IF NOT EXISTS 'licensed_crunchbase'")


def downgrade() -> None:
    # PostgreSQL cannot drop a value from an enum type; an unused value is harmless.
    pass
