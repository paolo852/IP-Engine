"""Pages of the screened projects on the EU's result platforms (T42)

Revision ID: 0034_screening_listings
Revises: 0033_screening
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0034_screening_listings"
down_revision: Union[str, None] = "0033_screening"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("screening_record", sa.Column("listings", postgresql.JSONB(), nullable=False, server_default="[]"))
    op.add_column("screening_record", sa.Column("listings_checked_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("screening_record", "listings_checked_at")
    op.drop_column("screening_record", "listings")
