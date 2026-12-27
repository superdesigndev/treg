"""enduserjob: which end user a job, task or result id belongs to

Revision ID: 0147
Revises: 0146
Create Date: 2026-12-04

One row per id an answer gave to an end user, so only that end user may read the result. Additive:
one new empty table, no foreign key (AGENTS.md). Team deletion removes its rows in code
(ORG_SCOPED_MODELS). Rollback: drop the table; a build without it does not check.
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0147"
down_revision: str | Sequence[str] | None = "0146"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "enduserjob",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("end_user_id", sa.Integer(), nullable=False),
        sa.Column("provider", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("resource_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("org_id", "end_user_id", "provider", "kind", "resource_id",
                            name="uq_enduserjob_owner"),
    )
    op.create_index("ix_enduserjob_end_user_id", "enduserjob", ["end_user_id"])


def downgrade() -> None:
    op.drop_index("ix_enduserjob_end_user_id", table_name="enduserjob")
    op.drop_table("enduserjob")
