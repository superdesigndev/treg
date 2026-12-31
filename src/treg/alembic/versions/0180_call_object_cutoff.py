"""callobjectcutoff, and an index to look a call up among the removals

Revision ID: 0180
Revises: 0179
Create Date: 2026-12-30

Additive: a new empty table with no foreign key and no backfill, and an index on
`callrecordremoval (org_id, call_ref)`, which had its primary key only
(docs/context/architecture/archive.md, "Call objects").

The index is built inside the transaction: the table has one row per erased call or deleted team, so
the erasures and deletions that wait for the build wait for a moment only.

Rollback: `downgrade` drops the index and leaves the table. A row can be the only record that a
team's objects must still be deleted. The older build ignores the table, and `upgrade` accepts one
that is there.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0180"
down_revision: str | Sequence[str] | None = "0179"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "ix_callrecordremoval_org_id_call_ref"


def upgrade() -> None:
    op.create_table(
        "callobjectcutoff",
        sa.Column("org_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("before", sa.DateTime(), nullable=False),
        sa.Column("due_at", sa.DateTime(), nullable=True),
        sa.Column("again_at", sa.DateTime(), nullable=False),
        sa.Column("position", sa.String(), nullable=True),
        sa.Column("pass_began_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("org_id"),
        if_not_exists=True,
    )
    op.create_index(INDEX, "callrecordremoval", ["org_id", "call_ref"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index(INDEX, table_name="callrecordremoval", if_exists=True)
