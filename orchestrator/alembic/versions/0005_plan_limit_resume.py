"""Resume a task automatically after the Claude plan limit resets (BUILD_SPEC 9)

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("resume_at", sa.DateTime(timezone=True)))
    op.add_column("tasks", sa.Column("plan_limit_resumes", sa.Integer, nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("tasks", "plan_limit_resumes")
    op.drop_column("tasks", "resume_at")
