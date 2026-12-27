"""endpoint stat repairs: failures in a row, and the position of an unfinished recount

Revision ID: 0170
Revises: 0169
Create Date: 2026-12-27

`treg-worker catalog stats` recounts a corrected endpoint-day in slices.
`endpointstatdirty.scan` keeps where it got to and `endpointstatdirty.failures` how many tries in a
row saved nothing (docs/context/architecture/data-model.md, `EndpointStatDirty`).

Additive: a constant default and a nullable column, so no rewrite, no backfill and no index. The
table holds one row per corrected endpoint-day that waits for its recount. Run it between two runs of
`catalog stats`: a recount can hold the table longer than this revision waits for its lock.

Rollback: the previous release runs unchanged beside both columns: its inserts get the default and
its recount reads the whole day. Roll the application back and leave them in place. `downgrade` drops
both, which loses only the progress of unfinished recounts; the markers stay.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0170"
down_revision: str | Sequence[str] | None = "0169"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("endpointstatdirty", sa.Column(
        "failures", sa.Integer(), nullable=False, server_default=sa.text("0")))
    op.add_column("endpointstatdirty", sa.Column("scan", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("endpointstatdirty", "scan")
    op.drop_column("endpointstatdirty", "failures")
