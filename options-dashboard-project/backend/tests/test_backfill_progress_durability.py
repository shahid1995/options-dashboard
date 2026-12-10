"""Issue #176 review — reported progress must match DURABLE state.

The review finding claimed that ``persisted`` / ``result.rows_inserted`` are
published before the transaction is durable, so a failing COMPLETED checkpoint
or a failing ``task_db.commit()`` would report rolled-back rows as progress.

Tracing the actual boundary shows the rows are **already committed** when the
persistence step returns: ``record_option_candles`` ends with ``db.commit()``
(``app/services/option_candles.py``). The checkpoint commit is a *later*,
separate transaction that cannot un-commit them.

So the correct contract — and the one these tests pin — is:

* a candle write that completes is durable, and its rows may be counted
  immediately;
* a failing COMPLETED checkpoint (or its commit) leaves those rows on disk, so
  the FAILED checkpoint must still report exactly the number persisted;
* a candle write that fails part-way is NOT knowable, so nothing is declared
  and nothing is counted.

Both directions matter: the tests fail if progress over-claims rows that were
rolled back, and they also fail if progress under-claims rows that are on disk.
"""

from __future__ import annotations

import asyncio
from datetime import date
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import IngestionCheckpoint, OptionCandle
from app.services import backfill_orchestrator as bo
from app.services.backfill_orchestrator import (
    PIPELINE_OPTIONS,
    BackfillOrchestrator,
    BackfillResult,
)
from app.services.upstox_client import UpstoxClient

INSTRUMENT = "NSE_FO|DURABILITY"

#: Three distinct 3-minute bars, so a partial/deduped write is distinguishable
#: from the full batch.
CANDLES = [
    [f"2024-10-03T09:{15 + index * 3:02d}:00+05:30", 150.5, 155.0, 148.0, 152.3, 5000, 0]
    for index in range(3)
]

#: Commit order inside one instrument task (``record_option_candles`` commits
#: the batch itself): 1 = RUNNING checkpoint, 2 = the candle batch,
#: 3 = the COMPLETED checkpoint.
CANDLE_COMMIT = 2
CHECKPOINT_COMMIT = 3


class _Spec:
    """Only the two attributes the task reads (no ORM row is required)."""

    instrument_key = INSTRUMENT
    expiry = date(2024, 10, 3)


class _FailingCommitSession:
    """A Session whose ``commit`` fails on the Nth call, then behaves.

    The failure handler's own commit (a FAILED checkpoint) is a later call and
    must still work, which is what makes the checkpoint assertions meaningful.
    """

    def __init__(self, inner, fail_on: int) -> None:
        self._inner = inner
        self._fail_on = fail_on
        self._commits = 0

    def commit(self) -> None:
        self._commits += 1
        if self._commits == self._fail_on:
            raise RuntimeError("simulated commit failure")
        self._inner.commit()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _factory(engine):
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


async def _run(engine, monkeypatch, *, fail_on_commit=None, fail_checkpoint=False,
               fail_record=False) -> BackfillResult:
    factory = _factory(engine)
    task_factory = (
        (lambda: _FailingCommitSession(factory(), fail_on_commit))
        if fail_on_commit is not None
        else factory
    )

    client = AsyncMock(spec=UpstoxClient)
    client.get_expired_historical_candles = AsyncMock(return_value=list(CANDLES))

    if fail_checkpoint:
        real_upsert = bo._upsert_checkpoint

        def failing_upsert(db, pipeline, instrument_key, status, **kwargs):
            if status == "COMPLETED":
                raise RuntimeError("simulated COMPLETED checkpoint failure")
            return real_upsert(db, pipeline, instrument_key, status, **kwargs)

        monkeypatch.setattr(bo, "_upsert_checkpoint", failing_upsert)

    if fail_record:
        from app.services import option_candles

        def failing_record(db, rows):
            raise RuntimeError("simulated candle write failure")

        monkeypatch.setattr(option_candles, "record_option_candles", failing_record)

    orchestrator_db = factory()
    try:
        orchestrator = BackfillOrchestrator(
            orchestrator_db, client, session_factory=task_factory
        )
        result = BackfillResult(operation="durability-test")
        await orchestrator._run_options_rate_limited(result, [_Spec()])
        return result
    finally:
        orchestrator_db.close()


def _durable_rows(engine) -> int:
    """Count rows from a NEW session, so only committed data is visible."""
    with _factory(engine)() as session:
        return session.scalar(select(func.count(OptionCandle.id))) or 0


def _checkpoint(engine) -> IngestionCheckpoint | None:
    with _factory(engine)() as session:
        return session.scalars(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS,
                IngestionCheckpoint.instrument_key == INSTRUMENT,
            )
        ).first()


@pytest.fixture()
def engine(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'durability.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


def test_a_committed_batch_is_reported_and_persisted(engine, monkeypatch):
    """Control: the same assertions must pass when nothing fails."""
    result = asyncio.run(_run(engine, monkeypatch))

    inserted = _durable_rows(engine)
    assert inserted > 0, "the control must actually store rows"
    assert result.rows_inserted == inserted
    checkpoint = _checkpoint(engine)
    assert checkpoint is not None
    assert checkpoint.status == "COMPLETED"
    assert checkpoint.items_processed == inserted
    assert result.errors == []


def test_the_candle_batch_is_durable_before_the_checkpoint_commit(engine, monkeypatch):
    """The premise of the finding: the write commits itself.

    With the COMPLETED checkpoint failing, the rows written by the persistence
    step are still visible from a new connection. This is why counting them is
    not "claiming uncommitted work" — and it is the fact the review assumed
    otherwise.
    """
    result = asyncio.run(_run(engine, monkeypatch, fail_checkpoint=True))

    inserted = _durable_rows(engine)
    assert inserted > 0, "the candle write must be durable on its own"
    assert result.rows_inserted == inserted
    assert result.errors


def test_a_failing_completion_checkpoint_reports_only_durable_rows(engine, monkeypatch):
    """A checkpoint failure must still declare exactly what is on disk."""
    asyncio.run(_run(engine, monkeypatch, fail_checkpoint=True))

    inserted = _durable_rows(engine)
    checkpoint = _checkpoint(engine)
    assert checkpoint is not None
    assert checkpoint.status == "FAILED"
    # Never fewer than persisted, never a count that was rolled back.
    assert checkpoint.items_processed == inserted


def test_a_failing_checkpoint_commit_reports_only_durable_rows(engine, monkeypatch):
    """``record_option_candles`` returned; its own commit; the final commit fails."""
    result = asyncio.run(_run(engine, monkeypatch, fail_on_commit=CHECKPOINT_COMMIT))

    inserted = _durable_rows(engine)
    assert inserted > 0
    assert result.rows_inserted == inserted
    checkpoint = _checkpoint(engine)
    assert checkpoint is not None
    assert checkpoint.status == "FAILED"
    assert checkpoint.items_processed == inserted


def test_a_failing_candle_commit_is_not_counted_as_progress(engine, monkeypatch):
    """The batch's own commit fails: nothing is durable, so nothing is declared."""
    result = asyncio.run(_run(engine, monkeypatch, fail_on_commit=CANDLE_COMMIT))

    assert _durable_rows(engine) == 0
    assert result.rows_inserted == 0
    assert result.errors, "the commit failure must still be reported"
    checkpoint = _checkpoint(engine)
    assert checkpoint is not None
    assert checkpoint.status == "FAILED"
    assert checkpoint.items_processed == 0


def test_a_failing_candle_write_declares_nothing(engine, monkeypatch):
    """The write itself fails: rows may be partially buffered, none durable."""
    result = asyncio.run(_run(engine, monkeypatch, fail_record=True))

    assert _durable_rows(engine) == 0
    assert result.rows_inserted == 0
    checkpoint = _checkpoint(engine)
    assert checkpoint is not None
    assert checkpoint.status == "FAILED"
    assert checkpoint.items_processed == 0
