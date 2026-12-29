"""Routed cost evidence: `callrecord.route_cost_hit` and the `routedcostday` fold

Revision ID: 0155
Revises: 0154
Create Date: 2026-12-15

One nullable column on `callrecord` with no default and no index, so PostgreSQL adds it without a
rewrite; and one new, empty table. No foreign key (AGENTS.md), no backfill: rows written before the
column carry NULL and are never cost evidence. Team deletion removes `routedcostday` rows in code
(ORG_SCOPED_MODELS).

Rollback: code older than this revision neither reads nor writes either; downgrade drops both.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0155"
down_revision: str | Sequence[str] | None = "0154"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "routedcostday",
        sa.Column("endpoint_id", sa.String(), primary_key=True),
        sa.Column("day", sa.String(), primary_key=True),
        sa.Column("org_id", sa.Integer(), primary_key=True),
        sa.Column("calls", sa.Integer(), nullable=False),
        sa.Column("hits", sa.Integer(), nullable=False),
        sa.Column("charged_micro", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )
    op.create_index("ix_routedcostday_day", "routedcostday", ["day"])
    op.add_column("callrecord", sa.Column("route_cost_hit", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("callrecord", "route_cost_hit")
    op.drop_index("ix_routedcostday_day", table_name="routedcostday")
    op.drop_table("routedcostday")
