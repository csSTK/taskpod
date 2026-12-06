"""Automatic revisions: the user's opt-in, and per task the count and the PR's last state

Revision ID: 0015
Revises: 0014
"""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("auto_revise_since", sa.DateTime(timezone=True)))
    op.add_column("tasks", sa.Column("auto_revisions", sa.Integer, nullable=False, server_default="0"))
    op.add_column("tasks", sa.Column("pr_state", sa.Text))


def downgrade() -> None:
    op.drop_column("tasks", "pr_state")
    op.drop_column("tasks", "auto_revisions")
    op.drop_column("users", "auto_revise_since")
