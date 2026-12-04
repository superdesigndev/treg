"""lifecycleemail + user.lifecycle_email_off_at: lifecycle email sends and the person's opt-out

Revision ID: 0142
Revises: 0141
Create Date: 2026-11-30

`application.lifecycle_email` claims one `lifecycleemail` row per person, flow and step before it
sends, and records Resend's id after (docs/context/architecture/lifecycle-email.md). The one-click
unsubscribe link sets `user.lifecycle_email_off_at`.

Additive: one new empty table and one nullable column, no foreign key, no backfill.

Rollback: `downgrade` drops both; a build without this revision sends no lifecycle email.
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0142"
down_revision: str | Sequence[str] | None = "0141"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lifecycleemail",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("flow", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("message_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.UniqueConstraint("user_id", "flow", "step", name="uq_lifecycleemail_user_flow_step"),
    )
    op.create_index("ix_lifecycleemail_user_id", "lifecycleemail", ["user_id"])
    op.create_index("ix_lifecycleemail_created_at", "lifecycleemail", ["created_at"])
    op.add_column("user", sa.Column("lifecycle_email_off_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.drop_column("lifecycle_email_off_at")
    op.drop_table("lifecycleemail")
