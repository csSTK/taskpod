"""Task templates, and the batch a task was submitted in

Revision ID: 0017
Revises: 0016
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("batch_id", UUID(as_uuid=True)))
    op.create_index("ix_tasks_batch_id", "tasks", ["batch_id"])
    op.create_table(
        "task_templates",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("prompt", sa.Text, nullable=False),
        sa.Column("repo", sa.Text),
        sa.Column("base_branch", sa.Text),
        sa.Column("shared", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("user_id", "name"),
    )
    op.create_index("ix_task_templates_user_id", "task_templates", ["user_id"])


def downgrade() -> None:
    op.drop_table("task_templates")
    op.drop_index("ix_tasks_batch_id", "tasks")
    op.drop_column("tasks", "batch_id")
