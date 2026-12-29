"""searchlog.task: the whole job an agent said its search was for

Revision ID: 0173
Revises: 0172
Create Date: 2026-12-28

Additive: one nullable column, no default, no index, no backfill. Rollback: drop it; a build
without it writes rows with no task.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0173"
down_revision: str | Sequence[str] | None = "0172"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("searchlog", sa.Column("task", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("searchlog") as batch:
        batch.drop_column("task")
