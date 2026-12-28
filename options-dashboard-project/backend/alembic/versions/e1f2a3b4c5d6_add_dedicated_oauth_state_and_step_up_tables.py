"""Add dedicated OAuth state and step-up proof tables.

Adds:
- platform_login_oauth_states (anonymous identity-only platform login state)
- broker_connect_oauth_states (authenticated BYO broker-connect state)
- step_up_proofs (single-use, purpose/user/session-bound step-up proofs)

No generic shared ``oauth_states`` table is used.

Revision ID: e1f2a3b4c5d6
Revises: d5e6f7a8b9c0
Create Date: 2026-12-27 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "e1f2a3b4c5d6"
down_revision = "d5e6f7a8b9c0"
branch_labels = None
depends_on = None


def _table_has_rows(bind, table_name: str) -> bool:
    count = bind.execute(sa.text(f"SELECT COUNT(*) FROM {table_name}")).scalar()
    return bool(count and int(count) > 0)


def upgrade() -> None:
    op.create_table(
        "platform_login_oauth_states",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("broker", sa.String(length=32), nullable=False, server_default="UPSTOX"),
        sa.Column("browser_nonce_hash", sa.String(length=64), nullable=True),
        sa.Column("return_path", sa.String(length=512), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("consumed_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_platform_login_oauth_states_state_hash",
        "platform_login_oauth_states",
        ["state_hash"],
        unique=True,
    )
    op.create_index(
        "ix_platform_login_oauth_states_expires_at",
        "platform_login_oauth_states",
        ["expires_at"],
    )

    op.create_table(
        "broker_connect_oauth_states",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("session_hash", sa.String(length=64), nullable=False),
        sa.Column("broker", sa.String(length=32), nullable=False, server_default="UPSTOX"),
        sa.Column("connection_id", sa.String(length=36), nullable=True),
        sa.Column("browser_nonce_hash", sa.String(length=64), nullable=True),
        sa.Column("return_path", sa.String(length=512), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("consumed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(
            ["connection_id"], ["broker_connections.id"], ondelete="SET NULL"
        ),
    )
    op.create_index(
        "ix_broker_connect_oauth_states_state_hash",
        "broker_connect_oauth_states",
        ["state_hash"],
        unique=True,
    )
    op.create_index(
        "ix_broker_connect_oauth_states_user_id",
        "broker_connect_oauth_states",
        ["user_id"],
    )
    op.create_index(
        "ix_broker_connect_oauth_states_session_hash",
        "broker_connect_oauth_states",
        ["session_hash"],
    )
    op.create_index(
        "ix_broker_connect_oauth_states_expires_at",
        "broker_connect_oauth_states",
        ["expires_at"],
    )

    op.create_table(
        "step_up_proofs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("session_hash", sa.String(length=64), nullable=False),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
    )
    op.create_index(
        "ix_step_up_proofs_token_hash", "step_up_proofs", ["token_hash"], unique=True
    )
    op.create_index("ix_step_up_proofs_user_id", "step_up_proofs", ["user_id"])
    op.create_index("ix_step_up_proofs_session_hash", "step_up_proofs", ["session_hash"])
    op.create_index("ix_step_up_proofs_purpose", "step_up_proofs", ["purpose"])
    op.create_index("ix_step_up_proofs_expires_at", "step_up_proofs", ["expires_at"])


def downgrade() -> None:
    bind = op.get_bind()
    for table_name in (
        "step_up_proofs",
        "broker_connect_oauth_states",
        "platform_login_oauth_states",
    ):
        if _table_has_rows(bind, table_name):
            raise RuntimeError(
                f"Refusing downgrade: {table_name} contains security state data"
            )

    op.drop_index("ix_step_up_proofs_expires_at", table_name="step_up_proofs")
    op.drop_index("ix_step_up_proofs_purpose", table_name="step_up_proofs")
    op.drop_index("ix_step_up_proofs_session_hash", table_name="step_up_proofs")
    op.drop_index("ix_step_up_proofs_user_id", table_name="step_up_proofs")
    op.drop_index("ix_step_up_proofs_token_hash", table_name="step_up_proofs")
    op.drop_table("step_up_proofs")

    op.drop_index(
        "ix_broker_connect_oauth_states_expires_at",
        table_name="broker_connect_oauth_states",
    )
    op.drop_index(
        "ix_broker_connect_oauth_states_session_hash",
        table_name="broker_connect_oauth_states",
    )
    op.drop_index(
        "ix_broker_connect_oauth_states_user_id",
        table_name="broker_connect_oauth_states",
    )
    op.drop_index(
        "ix_broker_connect_oauth_states_state_hash",
        table_name="broker_connect_oauth_states",
    )
    op.drop_table("broker_connect_oauth_states")

    op.drop_index(
        "ix_platform_login_oauth_states_expires_at",
        table_name="platform_login_oauth_states",
    )
    op.drop_index(
        "ix_platform_login_oauth_states_state_hash",
        table_name="platform_login_oauth_states",
    )
    op.drop_table("platform_login_oauth_states")
