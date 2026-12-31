"""callrecord.request_text: what a call asked, on its own row

Revision ID: 0179
Revises: 0178
Create Date: 2026-12-30

One nullable text column with no default: a catalog-only ALTER, no table rewrite. Nothing writes it
yet, so every row keeps NULL (docs/context/architecture/data-model.md, "The request on a call's row").

**A copy of `callrecord` kept outside this database must accept the column first.** A job that copies
the table and does not know the column can stop, or drop it unseen.

On PostgreSQL the ALTER locks `callrecord` and every week of it, and `lock_timeout` limits each of
those waits, not their sum. So SHARE UPDATE EXCLUSIVE is taken on all of them first. An autovacuum
gives way to it, and no call record waits behind it. The ALTER then waits for open readers and
writers of `callrecord`, and once more for each week that a session reads by its own name.

Before that comes the lock of `call_record_partitions._attach`: a week being made has read
`callrecord` and then waits for its lock, so the two would wait for each other.

A week that retention has detached, or half detached, and `callrecord_legacy` do not get the column.

Rollback: the older build ignores the column. `downgrade` drops it, with what it holds.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0179"
down_revision: str | Sequence[str] | None = "0178"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_ADVISORY_KEY = 0x63726563  # call_record_partitions: one creator of a week at a time


def _first_locks() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute(f"SELECT pg_advisory_xact_lock({_ADVISORY_KEY})")
        op.execute("LOCK TABLE callrecord IN SHARE UPDATE EXCLUSIVE MODE")


def upgrade() -> None:
    _first_locks()
    op.add_column("callrecord", sa.Column("request_text", sa.Text(), nullable=True))


def downgrade() -> None:
    _first_locks()
    op.drop_column("callrecord", "request_text")
