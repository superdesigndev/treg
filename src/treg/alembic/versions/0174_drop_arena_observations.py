"""drop arenaobservation and arenaobservationday

Revision ID: 0174
Revises: 0173
Create Date: 2026-12-29

Only the retired `treg-worker arena insights` read or wrote these tables. They held facts derived
from calls inside a 30-day window. The last publication lives in `arenainsightstate`, which stays.

Lock and expected duration: `DROP TABLE` takes ACCESS EXCLUSIVE on each table and removes its
files, without reading its rows.

Rollback floor: older code runs on this schema with `treg-worker arena insights` stopped. The
downgrade creates the tables empty and sends the collector back to the start of its window, so it
rebuilds before it publishes over the kept publication.
"""
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0174"
down_revision: str | Sequence[str] | None = "0173"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
contract = True


def upgrade() -> None:
    op.drop_table("arenaobservationday")
    op.drop_table("arenaobservation")


def downgrade() -> None:
    op.create_table("arenaobservation",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("endpoint", sa.String(), nullable=False),
        sa.Column("task", sa.String(), nullable=False),
        sa.Column("input", sa.String(), nullable=False),
        sa.Column("request_hash", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False))
    op.create_index("ix_arenaobservation_window", "arenaobservation", ["version", "created_at"])
    op.create_index("ix_arenaobservation_request", "arenaobservation", ["version", "endpoint", "input", "request_hash", "created_at"])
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
    state = sa.table("arenainsightstate", sa.column("cursor", sa.BigInteger()),
                     sa.column("resume_cursor", sa.BigInteger()), sa.column("updated_at", sa.DateTime()),
                     sa.column("rolled_until", sa.DateTime()))
    # A due `updated_at`, not NULL: NULL means a cycle is under way and would keep its old cutoff.
    op.execute(state.update().values(cursor=0, resume_cursor=0, updated_at=datetime(2000, 1, 1),
                                     rolled_until=None))
