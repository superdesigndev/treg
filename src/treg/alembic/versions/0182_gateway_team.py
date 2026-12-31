"""gatewayteam, gatewayexport and org.on_gateway: teams whose calls a separate call gateway runs

Revision ID: 0182
Revises: 0181
Create Date: 2026-12-31

Additive: two small tables without a foreign key and one column with a server default, so the add rewrites no row.
No team is on a gateway until staff move one.

Rollback: take every team back first. A build without this revision would run the calls of a team whose balance a
gateway already spends.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0182"
down_revision: str | Sequence[str] | None = "0181"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "gatewayteam",
        sa.Column("org_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("account", sa.String(), nullable=False, unique=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("moved_at", sa.DateTime(), nullable=True),
        sa.Column("opening_micro", sa.BigInteger(), nullable=False),
        sa.Column("counted", sa.JSON(), nullable=False),
    )
    op.create_table(
        "gatewayexport",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("digest", sa.String(), nullable=False),
        sa.Column("rules", sa.String(), nullable=False),
        sa.Column("companies", sa.String(), nullable=False),
        sa.Column("unopened", sa.JSON(), nullable=False),
    )
    op.add_column("org", sa.Column("on_gateway", sa.Boolean(), nullable=False, server_default=sa.text("false")))


def downgrade() -> None:
    with op.batch_alter_table("org") as batch:
        batch.drop_column("on_gateway")
    op.drop_table("gatewayexport")
    op.drop_table("gatewayteam")
