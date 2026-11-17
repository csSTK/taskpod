"""Record when a failed task's remote work branch was deleted (M4 cleanup)

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("branch_deleted_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("tasks", "branch_deleted_at")
