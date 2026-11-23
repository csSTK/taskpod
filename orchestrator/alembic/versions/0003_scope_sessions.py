"""Scoping chats: a conversation with an agent that drafts the next task (BUILD_SPEC 15.1)

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "scope_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False, index=True),
        sa.Column("repo", sa.Text, nullable=False),
        sa.Column("base_branch", sa.Text, nullable=False, server_default="main"),
        sa.Column("status", sa.Text, nullable=False, server_default="queued", index=True),
        sa.Column("turn", sa.Integer, nullable=False, server_default="0"),
        sa.Column("job_name", sa.Text),
        sa.Column("isolation", sa.Text),
        sa.Column("draft", sa.Text),
        sa.Column("task_id", UUID(as_uuid=True), sa.ForeignKey("tasks.id")),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "scope_messages",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("session_id", UUID(as_uuid=True), sa.ForeignKey("scope_sessions.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("options", sa.Text),
        sa.Column("tools", sa.Text),
    )


def downgrade() -> None:
    op.drop_table("scope_messages")
    op.drop_table("scope_sessions")
