"""provider refusals per endpoint and day, and the team-hour rows they are counted from

Revision ID: 0172
Revises: 0170
Create Date: 2026-12-27

`treg-worker catalog stats` counts a provider's 429s on treg's shared key
(docs/context/architecture/catalog.md, "Rules for the published numbers"). `endpointdaystat.limited`
and `limited_teams` hold a day's count; `endpointrefusalhour` holds the last two days per team and
hour.

Additive: two columns with a constant default, so no rewrite, and one new, empty table. No backfill,
no foreign key. Run it between two runs of `catalog stats`: a day repair can hold `endpointdaystat`
longer than this revision waits for its lock.

Rollback: the previous release runs unchanged beside them and its inserts get the default; leave them
in place. `downgrade` drops both and loses only these counts.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0172"
down_revision: str | Sequence[str] | None = "0170"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "endpointrefusalhour",
        sa.Column("endpoint_id", sa.String(), primary_key=True),
        sa.Column("day", sa.String(), primary_key=True),
        sa.Column("hour", sa.Integer(), primary_key=True),
        sa.Column("org_id", sa.Integer(), primary_key=True),
        sa.Column("n", sa.Integer(), nullable=False),
    )
    for name in ("limited", "limited_teams"):
        op.add_column("endpointdaystat", sa.Column(
            name, sa.Integer(), nullable=False, server_default=sa.text("0")))


def downgrade() -> None:
    op.drop_column("endpointdaystat", "limited_teams")
    op.drop_column("endpointdaystat", "limited")
    op.drop_table("endpointrefusalhour")
