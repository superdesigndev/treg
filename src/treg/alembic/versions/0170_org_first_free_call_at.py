"""org: when the team was first served a free call

Revision ID: 0170
Revises: 0169
Create Date: 2026-12-27

A free call (`<id>:free`) leaves no call record and never sets `org.first_call_at`, so a team that
made only free calls looked like one that never called
(docs/context/architecture/policy-extensions.md, "The first free call").

Additive: one nullable column with no default, so PostgreSQL changes only its catalog: no rewrite, no
scan, no backfill, no index. It takes ACCESS EXCLUSIVE on `org`, a table every call reads, for that
instant; `env.py`'s session `lock_timeout` bounds the wait for it, `maintenance` retries, and a
timeout changes nothing. Existing rows keep NULL: free calls made before this left nothing to fill it from.

Rollback: the previous release runs unchanged beside the column, so roll the application back and
leave it in place. `downgrade` drops it.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0170"
down_revision: str | Sequence[str] | None = "0169"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("org", sa.Column("first_free_call_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("org", "first_free_call_at")
