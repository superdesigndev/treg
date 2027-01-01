"""callobjectpending: uploads and deletes of call objects that are still to do

Revision ID: 0177
Revises: 0176
Create Date: 2026-12-30

Additive: a new empty table, no foreign key, no backfill. No code of this revision's build writes it
on its own (docs/context/architecture/archive.md, "Call objects").

Rollback: `downgrade` leaves the table. A row can be the only copy of a call's bytes, or the only
record that an object must still be deleted. The older build ignores the table, and `upgrade` accepts
one that is there.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0177"
down_revision: str | Sequence[str] | None = "0176"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "callobjectpending",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False),
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("call_ref", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=True),
        sa.Column("called_at", sa.DateTime(), nullable=True),
        sa.Column("version", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("due_at", sa.DateTime(), nullable=True),
        sa.Column("again_at", sa.DateTime(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("org_id", "call_ref", name="uq_callobjectpending_org_id_call_ref"),
        if_not_exists=True,
        sqlite_autoincrement=True,
    )
    op.create_index("ix_callobjectpending_due_at", "callobjectpending", ["due_at"], if_not_exists=True)


def downgrade() -> None:
    pass
