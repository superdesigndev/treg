"""callrecordremoval: which call records were deleted or erased

Revision ID: 0167
Revises: 0166
Create Date: 2026-12-22

A copy of `callrecord` kept outside this database cannot see a team's deletion or an erasure of
specific calls. Each writes its rows here in its own transaction
(docs/context/architecture/data-model.md, "Removals of call records").

Additive: one new empty table, no foreign key (the rows outlive their team), no index beyond the
primary key, no backfill. It takes no lock on an existing table. The previous release runs
unchanged beside it, and its removals write no row.

Rollback: undo the application in a commit that keeps this revision, and leave the table in place.
`downgrade` drops the table and what it lists; run it only once nothing writes to it, because this
build's team deletions and erasures fail without the table.
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0167"
down_revision: str | Sequence[str] | None = "0166"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "callrecordremoval",
        # SQLite numbers rows by itself only in an INTEGER primary key, which is 64-bit there.
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("call_ref", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("trimmed", sa.Boolean(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("callrecordremoval")
