"""Store revocable Wrapped snapshots and anonymous wall projections."""

import sqlalchemy as sa
from alembic import op

revision = "0160"
down_revision = "0159"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "wrapped_shares",
        sa.Column("token", sa.String(), primary_key=True),
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("created_by_user_id", sa.Integer(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("show_on_wall", sa.Boolean(), nullable=False),
        sa.Column("archetype_title", sa.String(), nullable=False),
        sa.Column("activity_band", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime()),
    )
    op.create_index("ix_wrapped_shares_org", "wrapped_shares", ["org_id", "scope"])
    op.create_index(
        "ix_wrapped_shares_newest",
        "wrapped_shares",
        ["created_at", "token"],
        postgresql_where=sa.text("show_on_wall IS TRUE AND revoked_at IS NULL"),
        sqlite_where=sa.text("show_on_wall IS 1 AND revoked_at IS NULL"),
    )
    op.create_index(
        "ix_wrapped_shares_activity",
        "wrapped_shares",
        ["activity_band", "created_at", "token"],
        postgresql_where=sa.text("show_on_wall IS TRUE AND revoked_at IS NULL"),
        sqlite_where=sa.text("show_on_wall IS 1 AND revoked_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("wrapped_shares")
