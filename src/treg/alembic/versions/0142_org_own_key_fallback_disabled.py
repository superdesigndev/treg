"""org.own_key_fallback_disabled: a team's opt-out of the own-key fallback

Revision ID: 0142
Revises: 0141
Create Date: 2026-11-30

Additive: one NOT NULL boolean with a `false` server default, so existing teams start with the
fallback on and older code still inserts orgs.

Rollback: `downgrade` drops the column; a build without this revision never reads it.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0142"
down_revision: str | Sequence[str] | None = "0141"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("org", sa.Column("own_key_fallback_disabled", sa.Boolean(), nullable=False,
                                   server_default=sa.text("false")))


def downgrade() -> None:
    with op.batch_alter_table("org") as batch:
        batch.drop_column("own_key_fallback_disabled")
