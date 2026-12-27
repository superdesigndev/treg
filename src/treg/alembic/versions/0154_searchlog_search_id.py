"""searchlog.search_id: the id an agent search's analytics event carries

Revision ID: 0154
Revises: 0153
Create Date: 2026-12-15

Additive: one nullable column, no default, no index, no backfill. Rollback: drop it; a build
without it writes rows with no id.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0154"
down_revision: str | Sequence[str] | None = "0153"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("searchlog", sa.Column("search_id", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("searchlog") as batch:
        batch.drop_column("search_id")
