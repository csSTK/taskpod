"""Notifications: the user's webhook, what each task last notified, and the notifications

Revision ID: 0012
Revises: 0011
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("notify_webhook", sa.Text))  # AES-GCM under the master key (vault)
    op.add_column("users", sa.Column("notify_webhook_host", sa.Text))
    # Existing tasks stay NULL: the worker records their current state without notifying, so an
    # upgrade does not send a notification for every finished task. New tasks start at "".
    op.add_column("tasks", sa.Column("notified_state", sa.Text))
    op.create_table(
        "notifications",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_id", UUID(as_uuid=True), sa.ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("webhook_state", sa.Text, nullable=False),
        sa.Column("webhook_attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("webhook_next_at", sa.DateTime(timezone=True)),
        sa.Column("webhook_error", sa.Text),
    )
    op.create_index("ix_notifications_user_id", "notifications", ["user_id"])
    op.create_index("ix_notifications_task_id", "notifications", ["task_id"])
    op.create_index("ix_notifications_at", "notifications", ["at"])
    op.create_index("ix_notifications_webhook_state", "notifications", ["webhook_state"])


def downgrade() -> None:
    op.drop_table("notifications")
    op.drop_column("tasks", "notified_state")
    op.drop_column("users", "notify_webhook_host")
    op.drop_column("users", "notify_webhook")
