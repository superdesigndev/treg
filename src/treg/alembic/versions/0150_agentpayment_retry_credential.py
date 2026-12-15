"""agentpayment.retry_credential: the signed payment the reconciler settles again

Revision ID: 0150
Revises: 0149
Create Date: 2026-12-08

On a rail whose facilitator settles the same signed payment again with the same answer, treg keeps
the payment it was handed while the row is `settling`, and the reconciler resolves a lost answer by
settling it again instead of reading the chain. The signature only moves the payer's tokens to
treg's own address. Cleared when the row is settled or failed.

Additive: one nullable column, no default, no backfill. Rollback: drop it; a build without it reads
the chain for every `settling` row.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0150"
down_revision: str | Sequence[str] | None = "0149"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agentpayment", sa.Column("retry_credential", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("agentpayment") as batch:
        batch.drop_column("retry_credential")
