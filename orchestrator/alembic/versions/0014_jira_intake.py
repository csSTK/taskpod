"""Jira intake: users' Jira accounts

Revision ID: 0014
Revises: 0013
"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("jira_account", sa.Text))
    op.create_unique_constraint("users_jira_account_key", "users", ["jira_account"])


def downgrade() -> None:
    op.drop_constraint("users_jira_account_key", "users")
    op.drop_column("users", "jira_account")
