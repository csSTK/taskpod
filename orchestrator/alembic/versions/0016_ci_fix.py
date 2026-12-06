"""Fixing failing checks: the user's opt-in, and per task the count and the head last fixed

Revision ID: 0016
Revises: 0015
"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("auto_fix_ci_since", sa.DateTime(timezone=True)))
    op.add_column("tasks", sa.Column("ci_fixes", sa.Integer, nullable=False, server_default="0"))
    op.add_column("tasks", sa.Column("ci_fixed_sha", sa.Text))


def downgrade() -> None:
    op.drop_column("tasks", "ci_fixed_sha")
    op.drop_column("tasks", "ci_fixes")
    op.drop_column("users", "auto_fix_ci_since")
