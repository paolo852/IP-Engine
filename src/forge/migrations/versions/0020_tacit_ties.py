"""Layer-2 (tacit) ties: who reported them, for which asset, and who verified them

Revision ID: 0020_tacit_ties
Revises: 0019_follow_up
Create Date: 2026-12-11
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0020_tacit_ties"
down_revision: Union[str, None] = "0019_follow_up"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("relationship", sa.Column("asset_id", sa.Uuid(), nullable=True))
    op.add_column("relationship", sa.Column("reported_by", sa.String(length=128), nullable=True))
    op.add_column("relationship", sa.Column("how_known", sa.Text(), nullable=True))
    op.add_column("relationship", sa.Column("verified_by", sa.String(length=128), nullable=True))
    op.add_column("relationship", sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True))
    op.create_foreign_key("fk_relationship_asset", "relationship", "asset", ["asset_id"], ["id"],
                          ondelete="SET NULL")
    op.create_index("ix_relationship_asset", "relationship", ["asset_id"])


def downgrade() -> None:
    op.drop_index("ix_relationship_asset", table_name="relationship")
    op.drop_constraint("fk_relationship_asset", "relationship", type_="foreignkey")
    for col in ("verified_at", "verified_by", "how_known", "reported_by", "asset_id"):
        op.drop_column("relationship", col)
