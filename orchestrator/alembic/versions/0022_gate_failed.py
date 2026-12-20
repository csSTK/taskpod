"""Draft pull requests for work whose final checks did not pass

Revision ID: 0022
Revises: 0021
"""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("gate_failed", sa.Boolean(), nullable=False, server_default="false"))


def downgrade() -> None:
    op.drop_column("tasks", "gate_failed")
