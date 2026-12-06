"""Issue intake: users' GitHub logins, where a task came from, handled label events

Revision ID: 0013
Revises: 0012
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("github_login", sa.Text))
    op.create_unique_constraint("users_github_login_key", "users", ["github_login"])
    op.add_column("tasks", sa.Column("source", sa.Text))
    op.add_column("tasks", sa.Column("source_ref", sa.Text))
    op.add_column("tasks", sa.Column("source_url", sa.Text))
    op.create_table(
        "intake_items",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("key", sa.Text, nullable=False, unique=True),
        sa.Column("ref", sa.Text, nullable=False),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("outcome", sa.Text, nullable=False),
        sa.Column("task_id", UUID(as_uuid=True), sa.ForeignKey("tasks.id", ondelete="SET NULL")),
        sa.Column("at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("intake_items")
    op.drop_column("tasks", "source_url")
    op.drop_column("tasks", "source_ref")
    op.drop_column("tasks", "source")
    op.drop_constraint("users_github_login_key", "users")
    op.drop_column("users", "github_login")
