"""idempotentcall.response_object: the object holding a large retry answer

Revision ID: 0175
Revises: 0174
Create Date: 2026-12-29

Additive: one nullable column, no default, no index, no backfill. A build without it never runs such
a retry again, but answers it with the 410 of an answer that was not kept, and its call erasure
misses an answer still being uploaded. So set `TREG_IDEMPOTENCY_OBJECT_MIN_BYTES` only once every
web and worker process runs a build with this column, and to 0 a day before rolling back past it.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0175"
down_revision: str | Sequence[str] | None = "0174"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("idempotentcall", sa.Column("response_object", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("idempotentcall") as batch:
        batch.drop_column("response_object")
