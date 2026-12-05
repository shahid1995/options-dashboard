"""Day 50 — durable per-run ingestion checkpoint evidence.

``ingestion_checkpoint`` is a mutable resume marker keyed
``(pipeline, instrument_key)``: a later run overwrites ``run_id`` and with it
the evidence the earlier run produced, so a finished run's manifest metrics
could change after the fact (and a forced re-run could erase its audit trail).

This revision adds ``ingestion_checkpoint_history``, an append-only table
keyed ``(run_id, pipeline, instrument_key)``. The orchestrator snapshots a
checkpoint row into it before reassigning that row to another run, and manifest
refresh reads the union of live checkpoints and these snapshots for its run id.
No existing table, column or constraint is modified.
"""

from alembic import op
import sqlalchemy as sa

revision = "d50aa0000001"
down_revision = "d49aa0000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ``Base.metadata.create_all()`` based harnesses already materialize every
    # model table before stamping; a table that is present is by definition
    # already at this revision's shape, so creating it again would only fail.
    if sa.inspect(op.get_bind()).has_table("ingestion_checkpoint_history"):
        return
    op.create_table(
        "ingestion_checkpoint_history",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("run_id", sa.String(length=32), nullable=False),
        sa.Column("pipeline", sa.String(length=32), nullable=False),
        sa.Column("instrument_key", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("items_processed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("items_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("snapshot_at", sa.String(length=32), nullable=True),
        sa.UniqueConstraint(
            "run_id",
            "pipeline",
            "instrument_key",
            name="uq_ingestion_checkpoint_history_run",
        ),
    )
    op.create_index(
        "ix_ingestion_checkpoint_history_run_id",
        "ingestion_checkpoint_history",
        ["run_id"],
    )
    op.create_index(
        "ix_ingestion_checkpoint_history_pipeline",
        "ingestion_checkpoint_history",
        ["pipeline"],
    )
    op.create_index(
        "ix_ingestion_checkpoint_history_instrument_key",
        "ingestion_checkpoint_history",
        ["instrument_key"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_ingestion_checkpoint_history_instrument_key",
        table_name="ingestion_checkpoint_history",
    )
    op.drop_index(
        "ix_ingestion_checkpoint_history_pipeline",
        table_name="ingestion_checkpoint_history",
    )
    op.drop_index(
        "ix_ingestion_checkpoint_history_run_id",
        table_name="ingestion_checkpoint_history",
    )
    op.drop_table("ingestion_checkpoint_history")
