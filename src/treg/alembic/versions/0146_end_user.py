"""enduser + secret/pendingoauth end-user columns + org.connect_return_hosts: per-user connections

Revision ID: 0146
Revises: 0145
Create Date: 2026-11-30

A team's own customers ("end users") connect accounts through the team's connect links. `enduser`
holds one row per (team, the team's own id for that customer). `secret.end_user_id` marks a
connection as that end user's; null keeps it a team connection. `pendingoauth` carries the end user
and the return URL from the connect link to the callback. `org.connect_return_hosts` lists the hosts
an end user may be sent back to. `org.end_users_enabled` turns the feature on for a team; off for
every team until a super-admin sets it, and `org.end_user_providers` lists the providers those
customers may connect (null: none). `callrecord.end_user_id` is the end user a call named:
nullable, no default, no index, so adding it rewrites nothing; it comes last to hold that table's
lock the shortest.

Additive: one new empty table, nullable or defaulted columns, no foreign key (AGENTS.md), no
backfill. Team deletion removes `enduser` rows in code (ORG_SCOPED_MODELS).

Rollback: a build without this revision would take an end user's connection for the team's own, so
`downgrade` deletes those connections and unfinished links before it drops the marker.
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0146"
down_revision: str | Sequence[str] | None = "0145"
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
    op.add_column("org", sa.Column("end_users_enabled", sa.Boolean(), nullable=False,
                                   server_default=sa.text("false")))
    op.add_column("org", sa.Column("end_user_providers", sa.JSON(), nullable=True))
    op.add_column("callrecord", sa.Column("end_user_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.execute("DELETE FROM pendingoauth WHERE end_user_id IS NOT NULL")
    op.execute("DELETE FROM secret WHERE end_user_id IS NOT NULL")
    op.drop_column("callrecord", "end_user_id")
    with op.batch_alter_table("org") as batch:
        batch.drop_column("end_user_providers")
        batch.drop_column("end_users_enabled")
        batch.drop_column("connect_return_hosts")
    with op.batch_alter_table("pendingoauth") as batch:
        batch.drop_column("return_url")
        batch.drop_column("end_user_id")
    op.drop_index("ix_secret_end_user_id", table_name="secret")
    with op.batch_alter_table("secret") as batch:
        batch.drop_column("end_user_id")
    op.drop_index("ix_enduser_org_id", table_name="enduser")
    op.drop_table("enduser")
