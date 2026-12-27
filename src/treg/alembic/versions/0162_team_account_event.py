"""teamaccountevent: provider events about team accounts, applied once

Revision ID: 0162
Revises: 0161
Create Date: 2026-12-21

A provider with team accounts posts events about them (a number's renewal is due, its inbound
credit is used up, it was released) to one signed webhook (docs/context/architecture/team-accounts.md).
One row per event id, so a repeated delivery is applied once.

Additive: one new empty table, no foreign key (AGENTS.md), no backfill.

Rollback: `downgrade` drops the table; an event delivered again afterwards is applied again.
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0162"
down_revision: str | Sequence[str] | None = "0161"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "teamaccountevent",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("provider", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("event_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("event_type", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("org_id", sa.Integer(), nullable=True),
        sa.Column("account_ref", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default=""),
        sa.Column("number_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default=""),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("email_claimed_at", sa.DateTime(), nullable=True),
        sa.Column("emailed_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("provider", "event_id", name="uq_teamaccountevent_provider_event"),
    )


def downgrade() -> None:
    op.drop_table("teamaccountevent")
