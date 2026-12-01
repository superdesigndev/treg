"""enduser + secret/pendingoauth end-user columns + org.connect_return_hosts: per-user connections

Revision ID: 0145
Revises: 0144
Create Date: 2026-11-30

A team's own customers ("end users") connect accounts through the team's connect links. `enduser`
holds one row per (team, the team's own id for that customer). `secret.end_user_id` marks a
connection as that end user's; null keeps it a team connection. `pendingoauth` carries the end user
and the return URL from the connect link to the callback. `org.connect_return_hosts` lists the hosts
an end user may be sent back to.

Additive: one new empty table, nullable or defaulted columns, no foreign key (AGENTS.md), no
backfill. Team deletion removes `enduser` rows in code (ORG_SCOPED_MODELS).

Rollback: `downgrade` drops all of it; a build without this revision has no end-user connections,
so it must run only once no end-user connection exists.
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0145"
down_revision: str | Sequence[str] | None = "0144"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "enduser",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("external_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("label", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("created_by", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("org_id", "external_id", name="uq_enduser_org_external_id"),
    )
    op.create_index("ix_enduser_org_id", "enduser", ["org_id"])
    op.add_column("secret", sa.Column("end_user_id", sa.Integer(), nullable=True))
    op.create_index("ix_secret_end_user_id", "secret", ["end_user_id"])
    op.add_column("pendingoauth", sa.Column("end_user_id", sa.Integer(), nullable=True))
    op.add_column(
        "pendingoauth",
        sa.Column("return_url", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default=""),
    )
    op.add_column("org", sa.Column("connect_return_hosts", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("org") as batch:
        batch.drop_column("connect_return_hosts")
    with op.batch_alter_table("pendingoauth") as batch:
        batch.drop_column("return_url")
        batch.drop_column("end_user_id")
    op.drop_index("ix_secret_end_user_id", table_name="secret")
    with op.batch_alter_table("secret") as batch:
        batch.drop_column("end_user_id")
    op.drop_index("ix_enduser_org_id", table_name="enduser")
    op.drop_table("enduser")
