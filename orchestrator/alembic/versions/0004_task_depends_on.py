"""Start after: a task can wait for another task of the same user and repository

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("depends_on", UUID(as_uuid=True),
                                     sa.ForeignKey("tasks.id", ondelete="SET NULL")))
    op.add_column("tasks", sa.Column("depends_pending", sa.Text()))
    op.create_index("ix_tasks_depends_on", "tasks", ["depends_on"])


def downgrade() -> None:
    op.drop_index("ix_tasks_depends_on", table_name="tasks")
    op.drop_column("tasks", "depends_pending")
    op.drop_column("tasks", "depends_on")
