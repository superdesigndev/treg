"""tagspendday + tagspendrollupcursor: closed UTC days of settled tag spend, summed per tag value

Revision ID: 0141
Revises: 0140
Create Date: 2026-11-28

`money.tag_spent_since` (the tag spend cap a reserve checks) re-summed every tag row of the month
on every call. `tagspendday` holds one row per tag value per closed UTC day, filled by the
`treg-worker tagspend rollup` cron; the cursor row says which days it holds, and the cap read takes
those from here and the rest from `tagspend` (docs/context/architecture/money.md, "Tag spend
rollup").

Additive: two new empty tables, no foreign key, nothing else touched. No backfill here: until the
cron has rolled a day up the cap reads it from `tagspend` as before. The cron's first run starts
at the first day of the current month and rolls one day per transaction, reading `tagspend` over
its `created_at` index an hour at a time.

Rollback: `downgrade` drops both tables; a build without this revision reads `tagspend` only.
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0141"
down_revision: str | Sequence[str] | None = "0140"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tagspendday",
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("dim", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("val", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("day", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("amount_micro", sa.BigInteger(), nullable=False),
        sa.Column("calls", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("org_id", "dim", "val", "day"),
    )
    op.create_table(
        "tagspendrollupcursor",
        sa.Column("id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("first_day", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("next_day", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("rechecked_on", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("tagspendrollupcursor")
    op.drop_table("tagspendday")
