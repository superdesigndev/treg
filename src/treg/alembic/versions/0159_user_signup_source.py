"""The tool a user signed up from: `user.signup_source`

Revision ID: 0159
Revises: 0158
Create Date: 2026-12-18

One column with a constant default, so PostgreSQL adds it without a rewrite. Every existing user
carries '' (no source).

Rollback: code older than this revision neither reads nor writes it; downgrade drops it.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0159"
down_revision: str | Sequence[str] | None = "0158"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("user", sa.Column("signup_source", sa.String(), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("user", "signup_source")
