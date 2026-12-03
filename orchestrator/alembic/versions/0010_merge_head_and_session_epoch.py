"""Pin a requested merge to its head commit; per-user session epoch for logout revocation

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("merge_head_sha", sa.Text))
    op.add_column("users", sa.Column("session_epoch", sa.Integer, nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("users", "session_epoch")
    op.drop_column("tasks", "merge_head_sha")
