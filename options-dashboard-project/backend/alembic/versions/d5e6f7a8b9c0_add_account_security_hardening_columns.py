"""Add account security hardening columns (MFA + session inventory metadata).

Adds:
- users.mfa_enabled
- users.mfa_secret_encrypted
- users.mfa_recovery_codes_hashed
- users.password_changed_at
- user_sessions.user_agent
- user_sessions.ip_hash
- user_sessions.last_seen_at

Revision ID: d5e6f7a8b9c0
Revises: c4d5e6f7a8b9
Create Date: 2026-12-27 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "d5e6f7a8b9c0"
down_revision = "c4d5e6f7a8b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(
            sa.Column("mfa_enabled", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(sa.Column("mfa_secret_encrypted", sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column("mfa_recovery_codes_hashed", sa.Text(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("password_changed_at", sa.DateTime(), nullable=True)
        )

    with op.batch_alter_table("user_sessions") as batch_op:
        batch_op.add_column(sa.Column("user_agent", sa.String(length=256), nullable=True))
        batch_op.add_column(sa.Column("ip_hash", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("last_seen_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("user_sessions") as batch_op:
        batch_op.drop_column("last_seen_at")
        batch_op.drop_column("ip_hash")
        batch_op.drop_column("user_agent")

    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("password_changed_at")
        batch_op.drop_column("mfa_recovery_codes_hashed")
        batch_op.drop_column("mfa_secret_encrypted")
        batch_op.drop_column("mfa_enabled")
