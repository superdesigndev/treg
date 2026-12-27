"""Route variant of a remembered answer: `idempotentcall.route_variant`

Revision ID: 0156
Revises: 0155
Create Date: 2026-12-16

One nullable column with no default and no index, so PostgreSQL adds it without a rewrite. No
foreign key (AGENTS.md), no backfill: rows written before it replay without `X-Treg-Route-Variant`,
as they did.

Rollback: code older than this revision neither reads nor writes it; downgrade drops it.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0156"
down_revision: str | Sequence[str] | None = "0155"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("idempotentcall", sa.Column("route_variant", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("idempotentcall", "route_variant")
