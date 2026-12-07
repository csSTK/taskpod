"""Two-factor authentication with TOTP for local accounts

Revision ID: 0020
Revises: 0019
"""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("mfa_secret", sa.Text))
    op.add_column("users", sa.Column("mfa_enabled_at", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("mfa_last_step", sa.BigInteger))
    op.add_column("users", sa.Column("mfa_recovery", sa.Text))
    op.add_column("users", sa.Column("mfa_failures", sa.Integer, nullable=False, server_default="0"))
    op.add_column("users", sa.Column("mfa_locked_until", sa.DateTime(timezone=True)))


def downgrade() -> None:
    for column in ("mfa_locked_until", "mfa_failures", "mfa_recovery", "mfa_last_step", "mfa_enabled_at",
                   "mfa_secret"):
        op.drop_column("users", column)
