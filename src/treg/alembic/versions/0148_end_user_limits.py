"""end-user limits and the team's own platform choice

Revision ID: 0148
Revises: 0147
Create Date: 2026-12-05

`org.end_user_*` hold what every end user of the team gets, `enduser.*` one end user's own figures
and today's call count. `org.end_user_providers_off` lists the platforms the team turned off itself.
Additive columns; null changes nothing. Rollback: drop them; a build without them sets no limits.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0148"
down_revision: str | Sequence[str] | None = "0147"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = {
    "org": (
        sa.Column("end_user_daily_cap_micro", sa.BigInteger(), nullable=True),
        sa.Column("end_user_calls_per_day", sa.Integer(), nullable=True),
        sa.Column("end_user_providers_off", sa.JSON(), nullable=True),
    ),
    "enduser": (
        sa.Column("daily_cap_micro", sa.BigInteger(), nullable=True),
        sa.Column("calls_per_day", sa.Integer(), nullable=True),
        sa.Column("calls_today", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("calls_today_day", sa.Date(), nullable=True),
    ),
}


def upgrade() -> None:
    for table, columns in _COLUMNS.items():
        for column in columns:
            op.add_column(table, column.copy())


def downgrade() -> None:
    for table, columns in _COLUMNS.items():
        with op.batch_alter_table(table) as batch:
            for column in reversed(columns):
                batch.drop_column(column.name)
