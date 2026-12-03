"""Issue #160 — durable paper After Market Order (AMO) queue table.

Adds ``paper_amo_orders``: the queue record for a paper-only AMO. It holds the
scheduled session, the per-leg LIMIT prices frozen at queue time, the lifecycle
status and the cross-process claim/lease columns the scheduler uses.

Deliberately separate from ``paper_orders``/``order_statuses``: a queued AMO is
not a paper order, and no fill/position/cash/journal row exists until a
simulated fill succeeds at the eligible session.

Portability: only portable column types (String/Integer/Float/Text/DateTime),
no dialect-specific DDL, no server defaults and no ``FOR UPDATE`` semantics
required by the scheduler. The scheduler's cross-instance safety comes from
conditional ``UPDATE`` compare-and-swap on ``status`` + ``claim_token``, which
SQLite, PostgreSQL and CockroachDB all honour through row write conflicts.
"""

from alembic import op
import sqlalchemy as sa

revision = "e16aa0000001"
down_revision = "d49aa0000001"
branch_labels = None
depends_on = None


def _table_exists(bind, name: str) -> bool:
    """Idempotence guard for harness databases built by ``create_all()``.

    Same contract as ``f1a2b3c4d5e6``: a database bootstrapped from the ORM
    metadata and stamped at an earlier revision must still upgrade cleanly.
    """
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    if _table_exists(op.get_bind(), "paper_amo_orders"):
        return
    op.create_table(
        "paper_amo_orders",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column("amo_id", sa.String(length=40), nullable=False),
        sa.Column("client_order_id", sa.String(length=64), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("strategy_tag", sa.String(length=64), nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=True),
        sa.Column("starting_capital", sa.Float(), nullable=True),
        sa.Column("order_type", sa.String(length=8), nullable=False),
        sa.Column("time_in_force", sa.String(length=8), nullable=False),
        sa.Column("segment", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("session_date", sa.String(length=10), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("request_payload", sa.Text(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("error_count", sa.Integer(), nullable=False),
        sa.Column("claim_token", sa.String(length=36), nullable=True),
        sa.Column("claimed_at", sa.DateTime(), nullable=True),
        sa.Column("claim_expires_at", sa.DateTime(), nullable=True),
        sa.Column("processed_at", sa.DateTime(), nullable=True),
        sa.Column("execution_id", sa.String(length=40), nullable=True),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        sa.Column("failure_reason", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "user_id", "client_order_id", name="uq_amo_client_order"
        ),
    )
    op.create_index("ix_paper_amo_orders_user_id", "paper_amo_orders", ["user_id"])
    op.create_index("ix_paper_amo_orders_status", "paper_amo_orders", ["status"])
    op.create_index(
        "ix_paper_amo_orders_amo_id", "paper_amo_orders", ["amo_id"], unique=True
    )
    # The scheduler's due-scan: QUEUED rows ordered by their scheduled time.
    op.create_index(
        "ix_amo_due", "paper_amo_orders", ["status", "scheduled_for"]
    )


def downgrade() -> None:
    if not _table_exists(op.get_bind(), "paper_amo_orders"):
        return
    # Dropping the table drops its indexes on every supported backend.
    op.drop_table("paper_amo_orders")
