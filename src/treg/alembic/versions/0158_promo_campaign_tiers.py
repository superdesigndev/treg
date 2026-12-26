"""Promo campaign tiers: `promocampaign.tiers`

Revision ID: 0158
Revises: 0157
Create Date: 2026-12-18

One nullable JSON column with no default, so PostgreSQL adds it without a rewrite. No backfill:
NULL means one amount for every spot, which is what every existing campaign does.

Rollback: older code neither reads nor writes the column, so a campaign with tiers pays its
`amount_micro` for every spot again; downgrade drops the column.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0158"
down_revision: str | Sequence[str] | None = "0157"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("promocampaign", sa.Column("tiers", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("promocampaign", "tiers")
