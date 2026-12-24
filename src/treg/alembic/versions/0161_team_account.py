"""teamaccount: treg's sub-account at a provider for one team

Revision ID: 0161
Revises: 0160
Create Date: 2026-12-21

A provider marked `team_accounts` serves each team on treg's key from its own sub-account that treg
opens under treg's main account (docs/context/architecture/team-accounts.md). One row per opened
account: the provider's id for it, its key sealed under the team's org, and its state. A partial
unique index keeps one account per team and provider while it is not closed.

Additive: one new empty table, no foreign key (AGENTS.md), no backfill. A deleted team's row stays
until the provider has closed the account.

Rollback: `downgrade` drops the table. The sub-accounts it recorded stay open at the provider and
their keys are lost with it; close them there first.
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0161"
down_revision: str | Sequence[str] | None = "0160"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "teamaccount",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("provider", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("external_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("account_ref", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default=""),
        sa.Column("sealed_key", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default=""),
        sa.Column("status", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default="opening"),
        sa.Column("lease", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("provider", "external_id", name="uq_teamaccount_provider_external_id"),
    )
    op.create_index("ix_teamaccount_org_id", "teamaccount", ["org_id"])
    op.create_index(
        "uq_teamaccount_org_provider_open", "teamaccount", ["org_id", "provider"], unique=True,
        postgresql_where=sa.text("status <> 'closed'"), sqlite_where=sa.text("status <> 'closed'"))


def downgrade() -> None:
    op.drop_index("uq_teamaccount_org_provider_open", table_name="teamaccount")
    op.drop_index("ix_teamaccount_org_id", table_name="teamaccount")
    op.drop_table("teamaccount")
