"""user.review_offers_off_at: when a person said not to be offered reviews

Revision ID: 0178
Revises: 0177
Create Date: 2026-12-30

Additive: one nullable column, no backfill.

Rollback: `downgrade` drops it, and with it everyone's choice.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0178"
down_revision: str | Sequence[str] | None = "0177"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("user", sa.Column("review_offers_off_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.drop_column("review_offers_off_at")
