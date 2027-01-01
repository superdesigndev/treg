"""org.public_skills_disabled: a team's opt-out of the public skills

Revision ID: 0181
Revises: 0180
Create Date: 2026-12-31

Additive: one NOT NULL boolean with a `false` server default, so existing teams keep the skills and
older code still inserts orgs.

Rollback: `downgrade` drops the column; a build without this revision never reads it.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0181"
down_revision: str | Sequence[str] | None = "0180"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("org", sa.Column("public_skills_disabled", sa.Boolean(), nullable=False,
                                   server_default=sa.text("false")))


def downgrade() -> None:
    with op.batch_alter_table("org") as batch:
        batch.drop_column("public_skills_disabled")
