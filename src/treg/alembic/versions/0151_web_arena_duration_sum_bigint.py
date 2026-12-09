"""Web Arena duration sums become BIGINT: one endpoint's day can pass 2^31 milliseconds

Revision ID: 0151
Revises: 0150
Create Date: 2026-12-09

`duration_sum_ms` adds every successful call's duration for one endpoint and day. A busy endpoint's
sum no longer fits an `integer`, so every collector run failed on the same row and its cursor
stopped. Both tables hold one row per endpoint and day, so the rewrite is short. Only the worker
writes them.

Rollback floor: code older than this revision runs on BIGINT columns unchanged, so a code rollback
does not need the downgrade. The downgrade works only while every value still fits in `integer`.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0151"
down_revision: str | Sequence[str] | None = "0150"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
contract = True  # column type change; see the rollback floor note

_TABLES = ("webarenacalldaystat", "webarenaseeddaystat")


def upgrade() -> None:
    for table in _TABLES:
        with op.batch_alter_table(table) as batch:
            batch.alter_column("duration_sum_ms", existing_type=sa.Integer(), type_=sa.BigInteger(),
                               existing_nullable=False)


def downgrade() -> None:
    for table in _TABLES:
        with op.batch_alter_table(table) as batch:
            batch.alter_column("duration_sum_ms", existing_type=sa.BigInteger(), type_=sa.Integer(),
                               existing_nullable=False)
