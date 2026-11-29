"""Screenshots attached to scoping chat messages (BUILD_SPEC 15.2)

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scope_attachments",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("session_id", UUID(as_uuid=True), sa.ForeignKey("scope_sessions.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("message_id", sa.BigInteger, sa.ForeignKey("scope_messages.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("mime", sa.Text, nullable=False),
        sa.Column("size", sa.Integer, nullable=False),
        sa.Column("data", sa.LargeBinary),  # NULL once deleted; the row stays so the chat can say so
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_scope_attachments_session_id", "scope_attachments", ["session_id"])


def downgrade() -> None:
    op.drop_table("scope_attachments")
