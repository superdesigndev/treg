"""Arena observations by day, so a publication sums small rows instead of scanning the window

Revision ID: 0152
Revises: 0151
Create Date: 2026-12-09

A new table, empty, and one nullable column on a table of one row per rules version: no scan and no
data change. `rolled_until` NULL means no fact of that version is in the day rows; the collector
then folds the existing facts in bounded steps before it collects again.

Rollback: code older than this revision neither reads nor writes either. It also does not keep the
day rows current, so before this code runs again after a code rollback, set `rolled_until` to NULL
and the collector rebuilds them.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0152"
down_revision: str | Sequence[str] | None = "0151"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "arenaobservationday",
        *(sa.Column(name, sa.String(), primary_key=True)
          for name in ("version", "endpoint", "task", "input", "day")),
        *(sa.Column(name, sa.Integer(), nullable=False)
          for name in ("hits", "misses", "excluded", "unresolved", "unique_requests",
                       "unique_hits", "timed_hits")),
        sa.Column("durations", sa.JSON(), nullable=False),
        sa.Column("first_at", sa.DateTime(), nullable=False),
        sa.Column("last_at", sa.DateTime(), nullable=False),
    )
    op.add_column("arenainsightstate", sa.Column("rolled_until", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("arenainsightstate") as batch:
        batch.drop_column("rolled_until")
    op.drop_table("arenaobservationday")
