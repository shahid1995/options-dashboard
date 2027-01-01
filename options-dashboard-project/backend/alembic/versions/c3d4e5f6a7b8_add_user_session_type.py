"""Add session_type to user_sessions.

Records whether a session authenticated a platform identity (Google/email) or
a broker OAuth connection. This is session-scoped metadata and must not be
derived from users.identity_source.

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2027-01-01 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = "c3d4e5f6a7b8"
down_revision = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("user_sessions", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "session_type",
                sa.String(20),
                nullable=False,
                server_default="platform",
            )
        )

    # Legacy broker sessions persisted a BrokerToken row or were linked to a
    # broker connection. Sessions without either were platform sessions.
    op.execute(
        """
        UPDATE user_sessions
        SET session_type = 'broker'
        WHERE broker_connection_id IS NOT NULL
           OR EXISTS (
               SELECT 1 FROM broker_tokens
               WHERE broker_tokens.session_hash = user_sessions.session_hash
           )
        """
    )


def downgrade() -> None:
    with op.batch_alter_table("user_sessions", schema=None) as batch_op:
        batch_op.drop_column("session_type")
