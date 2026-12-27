"""Add per-user TOTP last accepted time-step counter (replay prevention).

Adds:
- users.last_totp_counter (nullable integer)

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
Create Date: 2026-12-27 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "f2a3b4c5d6e7"
down_revision = "e1f2a3b4c5d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("last_totp_counter", sa.Integer(), nullable=True))


def _table_has_rows(bind, table_name: str) -> bool:
    if not sa.inspect(bind).has_table(table_name):
        return False
    count = bind.execute(sa.text(f"SELECT COUNT(*) FROM {table_name}")).scalar()
    return bool(count and int(count) > 0)


def downgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(
        sa.text("SELECT COUNT(*) FROM users WHERE last_totp_counter IS NOT NULL")
    ).scalar()
    if count and int(count) > 0:
        raise RuntimeError(
            "Refusing downgrade: users.last_totp_counter contains replay-prevention data"
        )
    # Preflight refusal for the earlier revision's security state tables as
    # well, so a combined downgrade below e1f2a3b4c5d6 cannot partially drop
    # this column before refusing to drop populated state tables.
    for state_table in (
        "step_up_proofs",
        "broker_connect_oauth_states",
        "platform_login_oauth_states",
    ):
        if _table_has_rows(bind, state_table):
            raise RuntimeError(
                f"Refusing downgrade: {state_table} contains security state data"
            )
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("last_totp_counter")
