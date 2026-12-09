"""peoplesuppression: people who asked treg never to return their contact details

Revision ID: 0145
Revises: 0144
Create Date: 2026-12-01

One row per identifier (email, phone or LinkedIn slug), kept only as HMAC digests of its
normalized forms (docs/context/architecture/suppression.md); a phone's other forms go in
`extra_digests`. The call runtime reads every digest into memory; staff add rows through the admin
API.

Additive: one new empty table, no foreign key, nothing else touched.

Rollback: `downgrade` drops the table; a build without this revision has no suppression.
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0145"
down_revision: str | Sequence[str] | None = "0144"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "peoplesuppression",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("digest", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("extra_digests", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("added_by", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("request_received_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("kind", "digest", name="uq_peoplesuppression_kind_digest"),
    )


def downgrade() -> None:
    op.drop_table("peoplesuppression")
