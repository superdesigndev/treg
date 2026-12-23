"""provider resources: when one ends by itself, and what it is

Revision ID: 0168
Revises: 0167
Create Date: 2026-12-23

A cloud sandbox made on treg's key runs on a machine of a given size, for a lifetime paid up front,
and ends by itself. `providerresource.expires_at` is that end and `providerresource.details` what the
provider said of the machine (docs/context/architecture/team-accounts.md, "Team resources").

Additive: two nullable columns, no default, no rewrite, no backfill, no index. Existing rows keep
NULL in both, which means "lasts until deleted" and "nothing more to say".

Rollback: `downgrade` drops both. The previous release runs unchanged beside them, so roll the
application back and leave the columns in place.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0168"
down_revision: str | Sequence[str] | None = "0167"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("providerresource", sa.Column("expires_at", sa.DateTime(), nullable=True))
    op.add_column("providerresource", sa.Column("details", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("providerresource", "details")
    op.drop_column("providerresource", "expires_at")
