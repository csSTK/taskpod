"""Several Claude accounts per user, and which one a run used

Revision ID: 0019
Revises: 0018
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("token_limited_until", sa.DateTime(timezone=True)))
    op.add_column("tasks", sa.Column("claude_slot", sa.Integer))
    op.add_column("scope_sessions", sa.Column("claude_slot", sa.Integer))
    op.create_table(
        "claude_accounts",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("slot", sa.Integer, primary_key=True),
        sa.Column("label", sa.Text, nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("limited_until", sa.DateTime(timezone=True)),
    )
    # The hold used to be derived from paused tasks: carry it over to the token they ran on.
    op.execute("""
        UPDATE users SET token_limited_until = p.until
        FROM (SELECT user_id, max(resume_at) AS until FROM tasks
              WHERE status = 'waiting' AND resume_at > now() GROUP BY user_id) AS p
        WHERE users.id = p.user_id
    """)


def downgrade() -> None:
    op.drop_table("claude_accounts")
    op.drop_column("scope_sessions", "claude_slot")
    op.drop_column("tasks", "claude_slot")
    op.drop_column("users", "token_limited_until")
