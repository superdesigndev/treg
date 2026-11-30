"""trialusage: per-team, per-provider, per-UTC-day places taken from a provider's trial

Revision ID: 0143
Revises: 0142
Create Date: 2026-11-30

`domain.governance.trial_usage.take` admits a trial-pool call with one conditional upsert of the
team's row for the provider and day, so concurrent calls cannot overshoot the allowance; the call
gives its place back unless the provider answered 2xx (docs/context/architecture/money.md,
"Trial pools").

Additive: one new empty table, no foreign key, nothing else touched. No backfill: a team's first
call after the deploy starts the day's row at 1, so a team that already used part of today's
trial gets the rest of the day afresh, once.

Rollback: `downgrade` drops the table; a build without this revision counts audit rows instead.
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0143"
down_revision: str | Sequence[str] | None = "0142"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "trialusage",
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("provider", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("day", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("used", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("org_id", "provider", "day"),
    )


def downgrade() -> None:
    op.drop_table("trialusage")
