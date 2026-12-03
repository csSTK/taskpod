"""Merging task pull requests and releases (BUILD_SPEC 9)

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("merge_state", sa.Text))
    op.add_column("tasks", sa.Column("merge_detail", sa.Text))
    op.add_column("tasks", sa.Column("merge_requested_by", UUID(as_uuid=True), sa.ForeignKey("users.id")))
    op.add_column("tasks", sa.Column("merge_requested_at", sa.DateTime(timezone=True)))
    op.add_column("tasks", sa.Column("merged_at", sa.DateTime(timezone=True)))
    op.create_index("ix_tasks_merge_state", "tasks", ["merge_state"])
    op.create_table(
        "releases",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("repo", sa.Text, nullable=False, index=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("ref", sa.Text, nullable=False),
        sa.Column("sha", sa.Text, nullable=False),
        sa.Column("previous_sha", sa.Text),
        sa.Column("commits", sa.Integer, nullable=False, server_default="0"),
        sa.Column("url", sa.Text),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("releases")
    op.drop_index("ix_tasks_merge_state", "tasks")
    for column in ("merged_at", "merge_requested_at", "merge_requested_by", "merge_detail", "merge_state"):
        op.drop_column("tasks", column)
