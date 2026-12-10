"""peoplesuppression.request_id: group the entries of one opt-out request

Revision ID: 0153
Revises: 0152
Create Date: 2026-12-10

One NOT NULL column with an empty default: an entry staff add alone, and the key-check row, keep
the empty id, so every row that exists already keeps working and two such rows for one value still
collide. The entries of one request share a random id. The unique constraint moves from
(kind, digest) to (kind, digest, request_id), so a value two people listed is one row per request.
The table is small; the column has a constant default, so PostgreSQL adds it without a rewrite.
SQLite rebuilds the table in a batch.

Rollback floor: 0153 is a contract revision because it replaces a unique constraint. Code older
than this revision reads one row per value (`scalar_one_or_none`), so once two requests list the
same value it fails on that value. Downgrade restores the old constraint and drops the column; it
refuses while two rows share a kind and a digest. Remove the extra rows by hand first.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0153"
down_revision: str | Sequence[str] | None = "0152"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

contract = True

_OLD = "uq_peoplesuppression_kind_digest"
_NEW = "uq_peoplesuppression_kind_digest_request"


def upgrade() -> None:
    with op.batch_alter_table("peoplesuppression") as batch:
        batch.add_column(sa.Column("request_id", sa.String(), nullable=False, server_default=""))
        batch.drop_constraint(_OLD, type_="unique")
        batch.create_unique_constraint(_NEW, ["kind", "digest", "request_id"])


def downgrade() -> None:
    shared = op.get_bind().execute(sa.text(
        "SELECT 1 FROM peoplesuppression GROUP BY kind, digest HAVING COUNT(*) > 1 LIMIT 1")).first()
    if shared is not None:
        raise RuntimeError("two entries share a kind and a digest; remove the extra rows before downgrading")
    with op.batch_alter_table("peoplesuppression") as batch:
        batch.drop_constraint(_NEW, type_="unique")
        batch.create_unique_constraint(_OLD, ["kind", "digest"])
        batch.drop_column("request_id")
