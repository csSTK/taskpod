"""When a task's pull request was opened

Existing tasks take the end of the run that most likely opened it: the first that finished, else the
first that stopped with a draft or added nothing to earlier work, else the task's own end.

Revision ID: 0026
Revises: 0023
"""

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("pr_opened_at", sa.DateTime(timezone=True)))
    op.execute("""
        UPDATE tasks t SET pr_opened_at = COALESCE(
            (SELECT min(a.ended_at) FROM task_attempts a WHERE a.task_id = t.id AND a.end_reason = 'ok'),
            (SELECT min(a.ended_at) FROM task_attempts a
             WHERE a.task_id = t.id AND a.end_reason IN ('stopped', 'no_changes')),
            t.finished_at)
        WHERE t.pr_url IS NOT NULL""")


def downgrade() -> None:
    op.drop_column("tasks", "pr_opened_at")
