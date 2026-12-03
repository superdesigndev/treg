"""idempotentcall.response_encoding: how a retry copy's bytes are stored

Revision ID: 0146
Revises: 0145
Create Date: 2026-12-03

NULL means `response_body` holds the answer's exact bytes (every row written before this
revision); `zlib` means it holds them zlib-compressed, as the archive stores its bodies.

Additive: one nullable column with no default, a catalog-only change in Postgres.

Rollback: `downgrade` drops the column. Turn `TREG_IDEMPOTENCY_COMPRESS` off and let the
compressed rows expire first; a build without this revision would replay them as stored.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0146"
down_revision: str | Sequence[str] | None = "0145"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("idempotentcall", sa.Column("response_encoding", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("idempotentcall") as batch:
        batch.drop_column("response_encoding")
