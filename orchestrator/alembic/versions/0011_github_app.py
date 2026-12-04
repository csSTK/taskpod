"""The GitHub App created on the admin page (manifest flow), when Helm values name none

Revision ID: 0011
Revises: 0010
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "github_app",
        sa.Column("id", sa.Integer, primary_key=True),  # always 1: one App per installation
        sa.Column("app_id", sa.Text, nullable=False),
        sa.Column("slug", sa.Text, nullable=False),
        sa.Column("html_url", sa.Text, nullable=False),
        sa.Column("owner", sa.Text, nullable=False),
        sa.Column("private_key", sa.Text, nullable=False),  # AES-GCM under the master key (vault)
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("id = 1", name="github_app_single_row"),
    )


def downgrade() -> None:
    op.drop_table("github_app")
