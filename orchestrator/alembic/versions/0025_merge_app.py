"""The optional merge App, and what a merge fix is checked against

Revision ID: 0025
Revises: 0024
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

TASK_COLUMNS = ("merge_test_base", "merge_test_tree", "merge_review_sha")


def upgrade() -> None:
    op.create_table(
        "github_merge_app",
        sa.Column("id", sa.Integer, primary_key=True),  # always 1: one merge App per installation
        sa.Column("app_id", sa.Text, nullable=False),
        sa.Column("slug", sa.Text, nullable=False),
        sa.Column("html_url", sa.Text, nullable=False),
        sa.Column("owner", sa.Text, nullable=False),
        sa.Column("private_key", sa.Text, nullable=False),  # AES-GCM under the master key (vault)
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("id = 1", name="github_merge_app_single_row"),
    )
    for name in TASK_COLUMNS:
        op.add_column("tasks", sa.Column(name, sa.Text))


def downgrade() -> None:
    for name in TASK_COLUMNS:
        op.drop_column("tasks", name)
    op.drop_table("github_merge_app")
