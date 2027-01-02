"""teamconfigversion: a number that moves with a team's setup

Revision ID: 0176
Revises: 0175
Create Date: 2026-12-30

One small row per team whose tools, credentials, capability pins or deny rules ever changed, and row
0 for a change that names no single team (docs/context/architecture/multi-tenancy.md, "The team
snapshot"). Additive: a new empty table, no foreign key, no backfill. A missing row reads as 0.

Rollback: `downgrade` leaves the table. Every process of the newer build moves the version inside its
own setup and token-refresh commits, so dropping the table under one that still runs would fail those
commits. The older build ignores the table, and `upgrade` accepts one that is there. Turn
`TREG_TEAM_CONFIG_CACHE` off before an older build runs beside a newer one: the older one changes the
rows without moving the version.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0176"
down_revision: str | Sequence[str] | None = "0175"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "teamconfigversion",
        sa.Column("org_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("org_id"),
        if_not_exists=True,
    )


def downgrade() -> None:
    pass
