"""Promo campaign links: the `promocampaign` table and `creditblock.campaign_id`

Revision ID: 0157
Revises: 0156
Create Date: 2026-12-18

One new, empty table, and one nullable column on `creditblock` with no default and no index, so
PostgreSQL adds it without a rewrite. No foreign key (AGENTS.md), no backfill: every existing block
carries NULL and is not campaign credit.

Rollback: code older than this revision neither reads nor writes either; downgrade drops both.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0157"
down_revision: str | Sequence[str] | None = "0156"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "promocampaign",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("code", sa.String(), nullable=False, unique=True),
        sa.Column("amount_micro", sa.BigInteger(), nullable=False),
        sa.Column("cap", sa.Integer(), nullable=False),
        sa.Column("claimed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("ends_at", sa.DateTime(), nullable=True),
        sa.Column("video_allowed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("note", sa.String(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.add_column("creditblock", sa.Column("campaign_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("creditblock", "campaign_id")
    op.drop_table("promocampaign")
