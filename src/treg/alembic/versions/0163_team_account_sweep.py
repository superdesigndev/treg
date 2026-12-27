"""team accounts sweep: when a close began, and events by the day they came

Revision ID: 0163
Revises: 0162
Create Date: 2026-12-22

The hourly team accounts sweep (docs/context/architecture/team-accounts.md) alerts only on an
account that has kept failing to close for a day, so it needs when the first attempt began
(`teamaccount.close_started_at`), and it deletes events past their retention window in small
batches, which `ix_teamaccountevent_received_at` finds without a scan of the table.

Additive: one nullable column (no default, no rewrite), one index on a small table, no backfill.

Rollback: `downgrade` drops both; the sweep then fails on the missing column, so roll the
application back first.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0163"
down_revision: str | Sequence[str] | None = "0162"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("teamaccount", sa.Column("close_started_at", sa.DateTime(), nullable=True))
    op.create_index("ix_teamaccountevent_received_at", "teamaccountevent", ["received_at"])


def downgrade() -> None:
    op.drop_index("ix_teamaccountevent_received_at", table_name="teamaccountevent")
    op.drop_column("teamaccount", "close_started_at")
