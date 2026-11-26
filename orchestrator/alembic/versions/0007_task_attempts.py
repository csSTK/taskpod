"""Per attempt: timings, turns, tokens and API-equivalent cost of each run of a task (BUILD_SPEC 7)

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "task_attempts",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("task_id", UUID(as_uuid=True), sa.ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("trigger", sa.Text, nullable=False),
        sa.Column("queued_at", sa.DateTime(timezone=True)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("pod_started_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("end_reason", sa.Text),
        sa.Column("max_turns", sa.Integer),
        sa.Column("sessions", sa.Integer),
        sa.Column("turns", sa.Integer),
        sa.Column("peak_turns", sa.Integer),
        sa.Column("input_tokens", sa.BigInteger),
        sa.Column("output_tokens", sa.BigInteger),
        sa.Column("cache_read_tokens", sa.BigInteger),
        sa.Column("cache_creation_tokens", sa.BigInteger),
        sa.Column("cost_usd", sa.Float),
        sa.Column("models", sa.Text),
        sa.Column("usage_partial", sa.Boolean, nullable=False, server_default="false"),
        sa.UniqueConstraint("task_id", "attempt"),
    )
    op.create_index("ix_task_attempts_task_id", "task_attempts", ["task_id"])
    op.create_index("ix_task_attempts_ended_at", "task_attempts", ["ended_at"])


def downgrade() -> None:
    op.drop_table("task_attempts")
