"""Unified historical backfill orchestrator — Phase 7.24.5 / 7.24.8B.

Single, reliable, resumable CLI entry point for all historical data
ingestion into the local database.

Key architectural rules:
  - **CLI-only**: never runs on server startup, restart, or reload.
  - **Local-first**: checks existing data before requesting from Upstox.
  - **Idempotent**: repeated execution produces zero duplicates.
  - **Resumable**: interrupted backfills continue from checkpoints.
  - **One instrument at a time**: each instrument has independent
    transaction boundary, logging, and checkpoint.
  - **Raw data immutable**: never overwrites existing OHLCV/OI.
  - **No Greeks**: Greeks reconstruction is a separate pipeline.
  - **Bounded concurrency**: asyncio.Semaphore limits parallel requests.
  - **Adaptive**: reduces concurrency on 429 rate-limit responses.

Architecture::

    CLI (run_backfill.py)
          │
          ▼
    BackfillOrchestrator
          │
    ┌─────┴─────┐
    ▼           ▼
 UpstoxClient  Local Database
    │           │
    ▼           ▼
 Upstox API  contract_specs
             nifty_candles
             option_candles
             ingestion_log
             ingestion_checkpoint
             data_completeness
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Protocol

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    IngestionCheckpointHistory,
    ContractSpec,
    IngestionCheckpoint,
    IngestionLog,
    NiftyCandle,
    OptionCandle,
    DataCompleteness,
)
from app.services.upstox_client import (
    UpstoxClient,
    UpstoxAuthenticationError,
    UpstoxClientError,
    UpstoxRateLimitError,
)
from app.services.rate_limiter import GlobalRateLimiter, RateLimiterConfig

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

NIFTY_INDEX_KEY = "NSE_INDEX|Nifty 50"
NIFTY_SYMBOL = "NIFTY"
DEFAULT_INTERVAL_STR = "3min"
DEFAULT_INTERVAL_API = "3minute"
CANDLE_CHUNK_DAYS = 28  # Upstox 3-min limit: 1 month
REQUEST_DELAY_SECONDS = 3.0  # Conservative delay to avoid rate limiting

# Phase 7.24.8C: Concurrency constants (rate limiter replaces old adaptive logic)
DEFAULT_CONCURRENCY = 1       # Start conservatively; rate limiter auto-widens
MAX_CONCURRENCY = 6           # Safe ceiling from Phase 7.24.8A benchmarks
ADAPTIVE_REDUCE_THRESHOLD = 3  # Kept for backward compat; rate limiter is primary
ADAPTIVE_WINDOW_SIZE = 20
ADAPTIVE_COOLDOWN_SECONDS = 5.0

# Pipeline names for checkpoint
PIPELINE_CONTRACTS = "backfill_contracts"
PIPELINE_NIFTY = "backfill_nifty"
PIPELINE_OPTIONS = "backfill_options"


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------

@dataclass
class BackfillResult:
    """Aggregated result of a backfill operation."""
    operation: str
    started_at: str = ""
    completed_at: str = ""
    status: str = "PENDING"
    api_calls: int = 0
    rows_fetched: int = 0
    rows_inserted: int = 0
    rows_skipped: int = 0
    duplicates: int = 0
    errors: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Token bridge — connects in-memory token_store to UpstoxTokenManager
# ---------------------------------------------------------------------------

class TokenBridge:
    """Provides access token by checking persistent cache then in-memory store.

    This allows the CLI to work both with and without a running FastAPI server.
    """

    def __init__(self, session_id: str | None = None):
        self._session_id = session_id

    def get_token(self) -> str | None:
        # 1. Try persistent token cache
        from app.services.upstox_token_manager import UpstoxTokenManager
        manager = UpstoxTokenManager()
        token = manager.get_token()
        if token:
            return token

        # 2. Try in-memory token store (server running)
        from app.services.token_store import get_token
        return get_token(self._session_id) if self._session_id else None


# ---------------------------------------------------------------------------
# Checkpoint helpers
# ---------------------------------------------------------------------------

def _get_checkpoint(
    db: Session, pipeline: str, instrument_key: str,
) -> IngestionCheckpoint | None:
    """Get existing checkpoint for a pipeline+instrument."""
    return db.execute(
        select(IngestionCheckpoint).where(
            IngestionCheckpoint.pipeline == pipeline,
            IngestionCheckpoint.instrument_key == instrument_key,
        )
    ).scalar_one_or_none()


def _insert_history_snapshot(
    db: Session,
    *,
    run_id: str,
    pipeline: str,
    instrument_key: str,
    status: str,
    items_processed: int,
    items_total: int,
    error_message: str | None,
    now_str: str,
) -> IngestionCheckpointHistory:
    """Insert one run's snapshot, tolerating a concurrent writer that won.

    Review 4853428070: two runs can archive the SAME legacy marker at once (a
    regular and a forced options backfill run under different queue keys). Both
    pass the caller's ``already is None`` check, both add the row, and the
    unique constraint rejects the loser's next checkpoint commit — that run then
    records the instrument FAILED without ever reaching the fetch.

    The insert therefore runs in its own SAVEPOINT. A duplicate key from the
    competing writer rolls back only this insert; the snapshot that won is kept
    and the caller continues on the normal path.
    """
    row_sp = None
    try:
        # Per-statement isolation with a savepoint that is left OPEN, never
        # committed here (review 4854721582). On SQLite — where a committed
        # nested transaction is a real COMMIT — the old ``with`` block made
        # this history row durable the moment the block exited, so a later
        # rollback of the caller's checkpoint transaction left history
        # evidence for a checkpoint that never committed. Leaving the
        # savepoint open keeps the row inside the caller's outer transaction:
        # the checkpoint commit makes both durable, a rollback undoes both,
        # and a duplicate-key failure still rolls back only this insert (the
        # IntegrityError handler below, which rolls back to the savepoint).
        row_sp = db.begin_nested()
        row = IngestionCheckpointHistory(
            run_id=run_id,
            pipeline=pipeline,
            instrument_key=instrument_key,
            status=status,
            items_processed=items_processed,
            items_total=items_total,
            error_message=error_message,
            snapshot_at=now_str,
        )
        db.add(row)
        db.flush()
        return row
    except IntegrityError:
        if row_sp is not None:
            try:
                row_sp.rollback()
            except Exception:
                pass
        existing = db.scalar(
            select(IngestionCheckpointHistory).where(
                IngestionCheckpointHistory.run_id == run_id,
                IngestionCheckpointHistory.pipeline == pipeline,
                IngestionCheckpointHistory.instrument_key == instrument_key,
            )
        )
        if existing is None:  # pragma: no cover - the winner must be visible
            raise
        existing.status = status
        existing.items_processed = items_processed
        existing.items_total = items_total
        if error_message:
            existing.error_message = error_message
        existing.snapshot_at = now_str
        return existing


def _record_checkpoint_history(
    db: Session,
    *,
    run_id: str,
    pipeline: str,
    instrument_key: str,
    status: str,
    items_processed: int,
    items_total: int,
    error_message: str | None,
    now_str: str,
) -> None:
    """Keep this RUN's own snapshot of a checkpoint, keyed by its run id.

    Review 4841889057: ``ingestion_checkpoint`` is one mutable row per
    ``(pipeline, instrument_key)``, so two overlapping runs for the same
    instrument overwrite each other's row. The run that wrote its COMPLETED
    state first could then be reported as incomplete (its evidence gone), and
    the run that took the row over could be downgraded when the first run wrote
    again. Writing the run's OWN snapshot at every transition means each run's
    expected/observed record survives regardless of who holds the resume marker
    last. The row is upserted on ``(run_id, pipeline, instrument_key)`` so a
    run has exactly one snapshot per instrument, ending at its final state.
    """
    existing = db.scalar(
        select(IngestionCheckpointHistory).where(
            IngestionCheckpointHistory.run_id == run_id,
            IngestionCheckpointHistory.pipeline == pipeline,
            IngestionCheckpointHistory.instrument_key == instrument_key,
        )
    )
    if existing is None:
        _insert_history_snapshot(
            db,
            run_id=run_id,
            pipeline=pipeline,
            instrument_key=instrument_key,
            status=status,
            items_processed=items_processed,
            items_total=items_total,
            error_message=error_message,
            now_str=now_str,
        )
        return
    # The live row is a mutable resume marker; this table is the per-run
    # evidence ledger, so the same run updating its own row is not an archive
    # of a different run's work.
    existing.status = status
    existing.items_processed = items_processed
    existing.items_total = items_total
    if error_message:
        existing.error_message = error_message
    existing.snapshot_at = now_str


def _upsert_checkpoint(
    db: Session,
    pipeline: str,
    instrument_key: str,
    status: str,
    run_id: str | None = None,
    items_processed: int = 0,
    items_total: int = 0,
    error_message: str | None = None,
) -> IngestionCheckpoint:
    """Create or update a checkpoint record."""
    now_str = datetime.now(timezone.utc).isoformat()
    existing = _get_checkpoint(db, pipeline, instrument_key)

    if run_id:
        # The run's own evidence is recorded whatever happens to the shared
        # resume marker below (review 4841889057).
        _record_checkpoint_history(
            db,
            run_id=run_id,
            pipeline=pipeline,
            instrument_key=instrument_key,
            status=status,
            items_processed=items_processed,
            items_total=items_total,
            error_message=error_message,
            now_str=now_str,
        )

    if existing:
        # Reassigning this mutable resume marker to a DIFFERENT run would erase
        # the earlier run's evidence. Snapshot that run's row first, so its
        # manifest keeps reporting what it actually produced.
        if run_id and existing.run_id and existing.run_id != run_id:
            already = db.scalar(
                select(IngestionCheckpointHistory.id).where(
                    IngestionCheckpointHistory.run_id == existing.run_id,
                    IngestionCheckpointHistory.pipeline == pipeline,
                    IngestionCheckpointHistory.instrument_key == instrument_key,
                )
            )
            if already is None:
                # Conflict-safe: a competing run may archive the same legacy
                # marker first (review 4853428070).
                _insert_history_snapshot(
                    db,
                    run_id=existing.run_id,
                    pipeline=pipeline,
                    instrument_key=instrument_key,
                    status=existing.status,
                    items_processed=existing.items_processed,
                    items_total=existing.items_total,
                    error_message=existing.error_message,
                    now_str=now_str,
                )
        existing.status = status
        existing.items_processed = items_processed
        existing.items_total = items_total
        existing.updated_at = now_str
        if run_id:
            existing.run_id = run_id
        if error_message:
            existing.error_message = error_message
        if status == "COMPLETED":
            existing.completed_at = now_str
        elif status == "RUNNING" and not existing.started_at:
            existing.started_at = now_str
        return existing
    else:
        cp = IngestionCheckpoint(
            pipeline=pipeline,
            instrument_key=instrument_key,
            run_id=run_id,
            status=status,
            items_processed=items_processed,
            items_total=items_total,
            error_message=error_message,
            started_at=now_str if status == "RUNNING" else None,
            completed_at=now_str if status == "COMPLETED" else None,
            updated_at=now_str,
        )
        db.add(cp)
        db.flush()
        return cp


def _declared_progress(
    fetched: int | None,
    persisted: int | None,
) -> dict[str, int]:
    """Counts an incomplete option checkpoint may authoritatively declare.

    Day 48 Finding 7: ``missing_records`` is the unprocessed remainder of a
    DECLARED total, so FAILED/PENDING checkpoints must record what the
    attempt actually knows instead of zeroing the declaration:

    * ``fetched`` — the broker row count, known once the fetch returned;
    * ``persisted`` — rows this attempt stored, authoritative once
      persistence completed or provably never started (still 0).

    When either side is unknown (the fetch raised, or persistence failed
    mid-write), nothing is declared: an instrument that never declared a
    total has no remainder to report and must contribute nothing rather
    than an invented number.
    """
    if fetched is None or persisted is None:
        return {}
    return {"items_processed": persisted, "items_total": fetched}


class RejectedCandleBatch(RuntimeError):
    """The broker returned rows, and none of them survived validation.

    Review 4841889113: this used to fall through to a COMPLETED checkpoint
    with ``items_processed=0`` of ``items_total=N``, which marks the instrument
    finished and skips it on every later run until ``--force``. A rejected
    batch is a failed attempt, not an empty response: it must stay eligible for
    recovery.
    """


def _log_ingestion(
    db: Session,
    run_id: str,
    operation: str,
    status: str,
    instrument_key: str | None = None,
    expiry_date: str | None = None,
    session_date: str | None = None,
    api_calls: int = 0,
    rows_fetched: int = 0,
    rows_inserted: int = 0,
    rows_skipped: int = 0,
    duplicates: int = 0,
    error_category: str | None = None,
    error_message: str | None = None,
    metadata_json: str | None = None,
) -> None:
    """Write an ingestion log entry."""
    now_str = datetime.now(timezone.utc).isoformat()
    log = IngestionLog(
        run_id=run_id,
        operation=operation,
        instrument_key=instrument_key,
        expiry_date=expiry_date,
        session_date=session_date,
        started_at=now_str,
        completed_at=now_str if status in ("SUCCESS", "FAILED", "PARTIAL") else None,
        status=status,
        api_calls=api_calls,
        rows_fetched=rows_fetched,
        rows_inserted=rows_inserted,
        rows_skipped=rows_skipped,
        duplicates=duplicates,
        error_category=error_category,
        error_message=error_message,
        metadata_json=metadata_json,
    )
    db.add(log)
    db.flush()


# ---------------------------------------------------------------------------
# Backfill orchestrator
# ---------------------------------------------------------------------------

def resolve_nifty_window(
    db: Session,
    start_date: date | None = None,
    end_date: date | None = None,
) -> tuple[date, date]:
    """Resolve the effective NIFTY ingestion window (single authority).

    ``run_nifty`` consumes the returned dates for chunk generation, and the
    background-job governance manifest records the same dates as its
    coverage window, so the audit window can never diverge from the
    execution window.

    Rules (unchanged from the historical ``run_nifty`` defaults):
      * ``end_date`` defaults to today (UTC).
      * an explicit ``start_date`` is respected as-is.
      * a ``None`` start resolves to the earliest NIFTY contract expiry
        minus a 3-day buffer so ATM calculations have candles for every
        expiry, or 365 days before today when the registry is empty.
    """
    if end_date is None:
        end_date = datetime.now(timezone.utc).date()
    if start_date is None:
        earliest_expiry_str = db.scalar(
            select(func.min(ContractSpec.expiry)).where(
                ContractSpec.underlying == NIFTY_SYMBOL
            )
        )
        if earliest_expiry_str:
            earliest_expiry = datetime.strptime(
                earliest_expiry_str, "%Y-%m-%d"
            ).date()
            start_date = earliest_expiry - timedelta(days=3)
        else:
            start_date = end_date - timedelta(days=365)
    elif start_date > end_date:
        # Review 4841889076: a start after the end produced no chunks, so the
        # stage reported SUCCESS and the inverted window was recorded as
        # executed coverage. Reject it where the window is resolved, before any
        # search or manifest write, and keep a valid same-day range
        # (``start_date == end_date``) working.
        raise ValueError(
            "nifty coverage window is inverted: start "
            f"{start_date.isoformat()} is after end {end_date.isoformat()}"
        )
    return start_date, end_date


class BackfillOrchestrator:
    """Unified historical data backfill orchestrator.

    Usage::

        token_bridge = TokenBridge(session_id=sid)
        client = UpstoxClient(token_provider=token_bridge)
        orchestrator = BackfillOrchestrator(db, client)

        # Dry run
        await orchestrator.run_dry_run()

        # Full backfill
        await orchestrator.run_all()

        # ATM ±10 universe with concurrency
        await orchestrator.run_options(universe="ATM_10", concurrency=4)
    """

    def __init__(
        self,
        db: Session,
        client: UpstoxClient,
        *,
        dry_run: bool = False,
        force: bool = False,
        rate_limiter: GlobalRateLimiter | None = None,
        session_factory: Callable[[], Session] | None = None,
    ):
        self.db = db
        self.client = client
        self.dry_run = dry_run
        self.force = force
        # Optional per-task Session factory for the concurrent options path.
        # When omitted, one is derived from ``db``'s engine inside
        # ``_run_options_rate_limited``, so every existing direct/CLI caller
        # gets session isolation without any construction change.
        self._session_factory = session_factory
        self.run_id = f"backfill_{uuid.uuid4().hex[:12]}"
        self._api_calls = 0
        # Phase 7.24.8C: Global rate limiter (shared across workers)
        self._rate_limiter = rate_limiter or GlobalRateLimiter()
        # Backward-compat aliases used by existing tests
        self._current_concurrency = self._rate_limiter.concurrency
        self._recent_429_count = 0
        self._recent_request_count = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run_dry_run(self) -> dict:
        """Inspect database and report what would be fetched. Zero API calls."""
        plan: dict[str, Any] = {}

        # 1. Contract metadata status
        total_specs = self.db.scalar(select(func.count(ContractSpec.id))) or 0
        nifty_specs = self.db.scalar(
            select(func.count(ContractSpec.id)).where(ContractSpec.underlying == NIFTY_SYMBOL)
        ) or 0
        plan["contracts"] = {
            "total_in_registry": total_specs,
            "nifty_in_registry": nifty_specs,
        }

        # 2. NIFTY candle status
        nifty_count = self.db.scalar(select(func.count(NiftyCandle.id))) or 0
        nifty_earliest = self.db.scalar(
            select(NiftyCandle.open_time).order_by(NiftyCandle.open_time.asc()).limit(1)
        )
        nifty_latest = self.db.scalar(
            select(NiftyCandle.open_time).order_by(NiftyCandle.open_time.desc()).limit(1)
        )
        plan["nifty_candles"] = {
            "total": nifty_count,
            "earliest": str(nifty_earliest) if nifty_earliest else None,
            "latest": str(nifty_latest) if nifty_latest else None,
        }

        # 3. Option candle status
        option_count = self.db.scalar(select(func.count(OptionCandle.id))) or 0
        instruments_with_data = self.db.execute(
            select(OptionCandle.instrument_key).distinct()
        ).scalars().all()
        plan["option_candles"] = {
            "total": option_count,
            "instruments_with_data": len(instruments_with_data),
            "in_registry_missing_data": max(0, nifty_specs - len(instruments_with_data)),
        }

        # 4. Checkpoint status
        completed_checkpoints = self.db.scalar(
            select(func.count(IngestionCheckpoint.id)).where(
                IngestionCheckpoint.status == "COMPLETED"
            )
        ) or 0
        plan["checkpoints"] = {
            "completed": completed_checkpoints,
        }

        # 5. Estimated work
        contracts_to_fetch = max(0, nifty_specs - option_count)
        plan["estimated_work"] = {
            "contracts_needing_candles": contracts_to_fetch,
            "estimated_api_calls": contracts_to_fetch * 2,  # ~1-2 per contract
        }

        return plan

    async def run_all(
        self,
        *,
        stages: list[str] | None = None,
        nifty_start_date: date | None = None,
        nifty_end_date: date | None = None,
        options_concurrency: int | None = None,
    ) -> BackfillResult:
        """Run the full backfill pipeline.

        Parameters
        ----------
        stages:
            Which stages to run. Default: ["contracts", "nifty", "options"].
        nifty_start_date:
            Override start date for NIFTY backfill.  When *None*,
            the default is resolved AFTER the contracts stage so a freshly
            discovered registry extends the window (historical behavior).
        nifty_end_date:
            Override end date for NIFTY backfill.  When *None*, resolved
            once (today) together with the start, so the effective window
            is a single coherent pair.
        """
        if stages is None:
            stages = ["contracts", "nifty", "options"]

        result = BackfillResult(
            operation="backfill_all",
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        start_time = time.time()

        try:
            if "contracts" in stages:
                contract_result = await self.run_contracts()
                result.api_calls += contract_result.api_calls
                result.rows_fetched += contract_result.rows_fetched
                result.rows_inserted += contract_result.rows_inserted
                result.errors.extend(contract_result.errors)

            if "nifty" in stages:
                # Resolve the effective NIFTY window HERE — after contract
                # discovery — so an omitted start derives from the registry
                # as it exists post-discovery (historical behavior), and the
                # end is fixed once so it cannot drift past UTC midnight.
                effective_start, effective_end = resolve_nifty_window(
                    self.db, start_date=nifty_start_date, end_date=nifty_end_date
                )
                nifty_result = await self.run_nifty(
                    start_date=effective_start, end_date=effective_end
                )
                # Expose the actual window for audit consumers (Day 48
                # governance records exactly these bounds on the manifest).
                result.metadata["nifty_coverage_start"] = effective_start.isoformat()
                result.metadata["nifty_coverage_end"] = effective_end.isoformat()
                result.metadata["chunks"] = nifty_result.metadata.get("chunks", [])
                result.api_calls += nifty_result.api_calls
                result.rows_fetched += nifty_result.rows_fetched
                result.rows_inserted += nifty_result.rows_inserted
                result.errors.extend(nifty_result.errors)

            if "options" in stages:
                # Forward an explicitly requested concurrency so the option
                # stage's limiter ceiling reflects the caller's request;
                # when omitted, run_options keeps its own default (existing
                # CLI behavior is unchanged).
                if options_concurrency is not None:
                    options_result = await self.run_options(
                        concurrency=options_concurrency
                    )
                else:
                    options_result = await self.run_options()
                result.api_calls += options_result.api_calls
                result.rows_fetched += options_result.rows_fetched
                result.rows_inserted += options_result.rows_inserted
                result.rows_skipped += options_result.rows_skipped
                result.errors.extend(options_result.errors)

            result.status = "SUCCESS" if not result.errors else "PARTIAL"
        except UpstoxAuthenticationError:
            result.status = "FAILED"
            result.errors.append("Authentication failed. Please re-authenticate.")
            _log_ingestion(
                self.db, self.run_id, result.operation, "FAILED",
                error_category="AUTH_EXPIRED",
                error_message="Access token expired or invalid",
            )
            self.db.commit()
        except Exception as e:
            result.status = "FAILED"
            result.errors.append(f"Unexpected error: {e}")
            _log_ingestion(
                self.db, self.run_id, result.operation, "FAILED",
                error_category="UNKNOWN",
                error_message=str(e)[:500],
            )
            self.db.commit()

        result.completed_at = datetime.now(timezone.utc).isoformat()
        result.elapsed_seconds = round(time.time() - start_time, 2)
        return result

    # ------------------------------------------------------------------
    # Stage 1: Contract metadata
    # ------------------------------------------------------------------

    async def run_contracts(self, expiry: str | None = None) -> BackfillResult:
        """Discover and persist expired contract metadata from Upstox."""
        result = BackfillResult(operation="contract_metadata")
        start_time = time.time()

        try:
            # Discover available expiries
            raw_expiries = await self.client.get_expiries(NIFTY_INDEX_KEY)
            result.api_calls += 1
            self._api_calls += 1

            if not raw_expiries:
                result.status = "SUCCESS"
                result.completed_at = datetime.now(timezone.utc).isoformat()
                result.elapsed_seconds = round(time.time() - start_time, 2)
                return result

            expiries = sorted(raw_expiries)
            if expiry:
                expiries = [e for e in expiries if e == expiry]

            result.metadata["expiries_discovered"] = len(expiries)

            if self.dry_run:
                result.status = "DRY_RUN"
                result.metadata["expiries"] = expiries
                result.completed_at = datetime.now(timezone.utc).isoformat()
                result.elapsed_seconds = round(time.time() - start_time, 2)
                return result

            for exp_date in expiries:
                try:
                    raw_contracts = await self.client.get_contracts(
                        NIFTY_INDEX_KEY, exp_date
                    )
                    result.api_calls += 1
                    self._api_calls += 1
                    result.rows_fetched += len(raw_contracts)

                    if not raw_contracts:
                        continue

                    # Upsert contracts
                    inserted, idempotent = self._upsert_contracts(
                        raw_contracts, exp_date,
                    )
                    result.rows_inserted += inserted
                    result.rows_skipped += idempotent

                    time.sleep(REQUEST_DELAY_SECONDS)

                except UpstoxAuthenticationError:
                    raise
                except UpstoxClientError as e:
                    result.errors.append(f"Expiry {exp_date}: {e.message}")
                    logger.warning("Contract fetch failed for %s: %s", exp_date, e.message)
                except Exception as e:
                    result.errors.append(f"Expiry {exp_date}: {e}")

            result.status = "SUCCESS" if not result.errors else "PARTIAL"

        except UpstoxAuthenticationError as e:
            result.status = "FAILED"
            result.errors.append(f"Authentication failed: {e.message}")
        except Exception as e:
            result.status = "FAILED"
            result.errors.append(str(e))

        _log_ingestion(
            self.db, self.run_id, "contract_metadata", result.status,
            api_calls=result.api_calls,
            rows_fetched=result.rows_fetched,
            rows_inserted=result.rows_inserted,
            rows_skipped=result.rows_skipped,
            error_message=result.errors[0] if result.errors else None,
        )
        self.db.commit()
        result.completed_at = datetime.now(timezone.utc).isoformat()
        result.elapsed_seconds = round(time.time() - start_time, 2)
        return result

    def _upsert_contracts(
        self, raw_contracts: list[dict], expiry: str,
    ) -> tuple[int, int]:
        """Upsert contracts into contract_specs. Returns (inserted, idempotent)."""
        from app.services.contract_metadata import upsert_contract_specs, SOURCE_UPSTOX_EXPIRED

        source_ref = f"BACKFILL_ORCHESTRATOR/{NIFTY_SYMBOL}/{expiry}"
        results = upsert_contract_specs(
            self.db, raw_contracts,
            source=SOURCE_UPSTOX_EXPIRED,
            source_reference=source_ref,
        )
        inserted = sum(1 for r in results if r.action == "inserted")
        idempotent = sum(1 for r in results if r.action in ("idempotent", "filled_lot_size"))
        return inserted, idempotent

    # ------------------------------------------------------------------
    # Stage 2: NIFTY index candles
    # ------------------------------------------------------------------

    async def run_nifty(
        self,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> BackfillResult:
        """Fetch and persist NIFTY index candles."""
        result = BackfillResult(operation="nifty_candles")
        start_time = time.time()

        try:
            # Effective window resolution is owned by the shared resolver so
            # the governance manifest (Day 48) records exactly this window.
            start_date, end_date = resolve_nifty_window(
                self.db, start_date=start_date, end_date=end_date
            )

            # Generate chunks
            chunks = _generate_date_chunks(start_date, end_date, CANDLE_CHUNK_DAYS)
            result.metadata["total_chunks"] = len(chunks)

            if self.dry_run:
                result.status = "DRY_RUN"
                result.metadata["chunks"] = [
                    {"from": str(cs), "to": str(ce)} for cs, ce in chunks
                ]
                result.completed_at = datetime.now(timezone.utc).isoformat()
                result.elapsed_seconds = round(time.time() - start_time, 2)
                return result

            for chunk_start, chunk_end in chunks:
                # Resume: check if this chunk has data
                if not self.force and _chunk_has_data(
                    self.db, NIFTY_SYMBOL, chunk_start, chunk_end,
                ):
                    result.rows_skipped += 1
                    continue

                try:
                    to_str = chunk_end.isoformat()
                    from_str = chunk_start.isoformat()

                    candles = await self.client.get_historical_candles(
                        NIFTY_INDEX_KEY, to_str, from_str,
                    )
                    result.api_calls += 1
                    self._api_calls += 1
                    result.rows_fetched += len(candles)

                    if candles:
                        from app.services.candle_ingestion import normalize_candles
                        from app.services.nifty_candles import record_candles
                        from app.services.candle_validation import validate_candle

                        normalized = normalize_candles(candles, symbol=NIFTY_SYMBOL)
                        valid = [c for c in normalized if validate_candle(c, 0).is_valid]
                        inserted = record_candles(self.db, valid)
                        result.rows_inserted += inserted

                    time.sleep(REQUEST_DELAY_SECONDS)

                except UpstoxAuthenticationError:
                    raise
                except UpstoxClientError as e:
                    result.errors.append(f"Chunk {chunk_start}: {e.message}")
                except Exception as e:
                    result.errors.append(f"Chunk {chunk_start}: {e}")

            result.status = "SUCCESS" if not result.errors else "PARTIAL"

        except UpstoxAuthenticationError as e:
            result.status = "FAILED"
            result.errors.append(f"Authentication failed: {e.message}")
        except Exception as e:
            result.status = "FAILED"
            result.errors.append(str(e))

        _log_ingestion(
            self.db, self.run_id, "nifty_candles", result.status,
            api_calls=result.api_calls,
            rows_fetched=result.rows_fetched,
            rows_inserted=result.rows_inserted,
            rows_skipped=result.rows_skipped,
            error_message=result.errors[0] if result.errors else None,
        )
        self.db.commit()
        result.completed_at = datetime.now(timezone.utc).isoformat()
        result.elapsed_seconds = round(time.time() - start_time, 2)
        return result

    # ------------------------------------------------------------------
    # Stage 3: Option candles (one instrument at a time)
    # ------------------------------------------------------------------

    async def run_options(
        self,
        expiry: str | None = None,
        max_instruments: int | None = None,
        universe: str | None = None,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> BackfillResult:
        """Fetch and persist option candles for instruments in contract_specs.

        Processes instruments with bounded concurrency and independent checkpointing.
        Uses the global rate limiter for adaptive request pacing and 429 handling.

        Parameters
        ----------
        expiry:
            Optional filter to a specific expiry date.
        max_instruments:
            Optional cap on number of instruments to process.
        universe:
            "ATM_5", "ATM_10", "ATM_20", "ATM_30", or None for all.
        concurrency:
            Number of concurrent workers (default 1, max 6).  The rate
            limiter may adjust this dynamically at runtime.
        """
        result = BackfillResult(operation="option_candles")
        start_time = time.time()
        concurrency = max(1, min(concurrency, MAX_CONCURRENCY))
        # Apply this run's concurrency ceiling through the limiter's single
        # resizable gate. Never replace the synchronisation object: other
        # tasks may already hold slots on it (worker-lifetime limiter), and a
        # replacement would strand them.
        self._rate_limiter.apply_run_ceiling(concurrency)
        self._current_concurrency = self._rate_limiter.concurrency

        try:
            # Discover instruments from contract_specs
            stmt = select(ContractSpec).where(ContractSpec.underlying == NIFTY_SYMBOL)
            if expiry:
                stmt = stmt.where(ContractSpec.expiry == expiry)

            specs = self.db.execute(stmt).scalars().all()
            if not specs:
                result.status = "SUCCESS"
                result.completed_at = datetime.now(timezone.utc).isoformat()
                result.elapsed_seconds = round(time.time() - start_time, 2)
                return result

            # Phase 7.24.8B: Apply universe filter
            if universe:
                specs = self._filter_by_universe(specs, universe)
                result.metadata["universe"] = universe
                result.metadata["universe_instruments"] = len(specs)

            # Check which instruments already have data
            instruments_with_data = set(
                self.db.execute(
                    select(OptionCandle.instrument_key).distinct()
                ).scalars().all()
            )
            # Existing candles are NOT proof that an instrument finished: a
            # task can store 80 of 90 candles and then fail to write its
            # COMPLETED checkpoint. The checkpoint is the completion signal, so
            # an instrument whose checkpoint is missing, FAILED or PENDING stays
            # eligible even when it has durable candles. The candle upsert is
            # idempotent, so retrying an already-partially-stored instrument is
            # safe.
            # A COMPLETED marker only proves completion when it also declares
            # that every declared row was processed. The base revision could
            # store COMPLETED with items_processed=0 and items_total=1 after it
            # rejected a truncated candle, and older rows still carry that
            # shape. The candle upsert is idempotent, so trusting such a marker
            # would skip the instrument forever even after the broker recovers
            # (review 4853428073); it stays eligible instead.
            completed_checkpoints = set(
                self.db.execute(
                    select(IngestionCheckpoint.instrument_key).where(
                        IngestionCheckpoint.pipeline == PIPELINE_OPTIONS,
                        IngestionCheckpoint.status == "COMPLETED",
                        IngestionCheckpoint.items_processed
                        >= IngestionCheckpoint.items_total,
                    )
                ).scalars().all()
            )

            # Filter to instruments needing work. The checkpoint is the ONLY
            # completion signal: an instrument whose checkpoint is missing,
            # FAILED or PENDING stays eligible even when durable candles exist,
            # and a COMPLETED checkpoint means the work is done even if the
            # candle table is empty. Review 4817880403: the previous condition
            # OR-ed the candle set in, which re-ran every instrument with a
            # COMPLETED checkpoint but no candles.
            if not self.force:
                remaining = [
                    s for s in specs
                    if s.instrument_key not in completed_checkpoints
                ]
            else:
                remaining = list(specs)

            result.rows_skipped = len(specs) - len(remaining)
            result.metadata["total_instruments"] = len(specs)
            result.metadata["instruments_with_data"] = len(instruments_with_data)
            result.metadata["instruments_to_process"] = len(remaining)

            if max_instruments:
                remaining = remaining[:max_instruments]

            # Phase 7.24.8C: Set total instrument count for rate-limiter metrics
            await self._rate_limiter.set_total_instruments(len(remaining))

            if self.dry_run:
                result.status = "DRY_RUN"
                result.metadata["sample_instruments"] = [
                    {
                        "key": s.instrument_key,
                        "expiry": s.expiry,
                        "strike": s.strike_price,
                        "type": s.instrument_type,
                    }
                    for s in remaining[:10]
                ]
                result.completed_at = datetime.now(timezone.utc).isoformat()
                result.elapsed_seconds = round(time.time() - start_time, 2)
                return result

            # Phase 7.24.8C: Process with global rate limiter
            # The rate limiter handles both concurrency and pacing
            await self._run_options_rate_limited(result, remaining)

            # PARTIAL must survive even when the shortfall raised no error
            # string: any instrument this run checkpointed PARTIAL means
            # rows are missing, so SUCCESS would tell the queue the work is
            # done and it would never retry (review 4854721603). The queue
            # reads only this status and these errors — checkpoint rows are
            # not read by the retry decision.
            if not result.errors and remaining:
                partial_keys = self.db.execute(
                    select(IngestionCheckpoint.instrument_key).where(
                        IngestionCheckpoint.pipeline == PIPELINE_OPTIONS,
                        IngestionCheckpoint.run_id == self.run_id,
                        IngestionCheckpoint.status == "PARTIAL",
                    )
                ).scalars().all()
                for ik in partial_keys:
                    result.errors.append(
                        f"{ik}: PARTIAL checkpoint recorded for this run"
                    )
            result.status = "SUCCESS" if not result.errors else "PARTIAL"

        except UpstoxAuthenticationError as e:
            result.status = "FAILED"
            result.errors.append(f"Authentication failed: {e.message}")
        except Exception as e:
            result.status = "FAILED"
            result.errors.append(str(e))

        _log_ingestion(
            self.db, self.run_id, "option_candles", result.status,
            api_calls=result.api_calls,
            rows_fetched=result.rows_fetched,
            rows_inserted=result.rows_inserted,
            rows_skipped=result.rows_skipped,
            error_message=result.errors[0] if result.errors else None,
        )
        self.db.commit()
        result.completed_at = datetime.now(timezone.utc).isoformat()
        result.elapsed_seconds = round(time.time() - start_time, 2)
        return result

    # ------------------------------------------------------------------
    # Phase 7.24.8B: Universe filtering
    # ------------------------------------------------------------------

    def _filter_by_universe(
        self,
        specs: list[ContractSpec],
        universe: str,
    ) -> list[ContractSpec]:
        """Filter contract specs to ATM ± offset.

        Supported universes: ATM_5, ATM_10, ATM_20, ATM_30.
        Uses local NIFTY candles to compute historical ATM — no API calls.
        """
        offset_map = {
            "ATM_5": 5,
            "ATM_10": 10,
            "ATM_20": 20,
            "ATM_30": 30,
        }
        offset = offset_map.get(universe)
        if offset is None:
            logger.warning("Unknown universe '%s', returning all instruments", universe)
            return specs

        # Group specs by expiry
        expiry_specs: dict[str, list[ContractSpec]] = {}
        for s in specs:
            expiry_specs.setdefault(s.expiry, []).append(s)

        selected: list[ContractSpec] = []
        for exp, exp_specs in expiry_specs.items():
            atm = self._calculate_historical_atm(exp)
            if atm is None:
                # Cannot determine ATM — skip this expiry
                logger.warning("Cannot determine ATM for expiry %s, skipping", exp)
                continue

            # Get sorted unique strikes for this expiry
            strikes = sorted(set(s.strike_price for s in exp_specs))
            if not strikes:
                continue

            # Find ATM index
            atm_index = min(range(len(strikes)), key=lambda i: abs(strikes[i] - atm))

            # Calculate range
            low_idx = max(0, atm_index - offset)
            high_idx = min(len(strikes) - 1, atm_index + offset)
            range_strikes = set(strikes[low_idx:high_idx + 1])

            # Select instruments in range
            for s in exp_specs:
                if s.strike_price in range_strikes:
                    selected.append(s)

        logger.info(
            "Universe %s: selected %d instruments from %d total",
            universe, len(selected), len(specs),
        )
        return selected

    def _calculate_historical_atm(self, expiry: str) -> float | None:
        """Calculate historical ATM strike for a given expiry using local NIFTY candles.

        No API calls — uses only local database data.

        The ATM reference price is the NIFTY opening price ON the expiry date
        itself (the 09:15 opening candle), not the previous trading day's close.
        """
        try:
            exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None

        from datetime import timedelta
        day_start = datetime.combine(exp_date, datetime.min.time())
        day_end = datetime.combine(exp_date + timedelta(days=1), datetime.min.time())

        # Find the first NIFTY candle on the expiry date (opening candle at 09:15)
        nifty_row = self.db.execute(
            select(NiftyCandle.open_time, NiftyCandle.open)
            .where(NiftyCandle.symbol == NIFTY_SYMBOL)
            .where(NiftyCandle.interval == DEFAULT_INTERVAL_STR)
            .where(NiftyCandle.open_time >= day_start)
            .where(NiftyCandle.open_time < day_end)
            .order_by(NiftyCandle.open_time.asc())
            .limit(1)
        ).first()

        if not nifty_row:
            return None

        ref_price = nifty_row[1]

        # Find nearest strike in contract_specs for this expiry
        specs = self.db.execute(
            select(ContractSpec.strike_price)
            .where(ContractSpec.expiry == expiry)
            .where(ContractSpec.underlying == NIFTY_SYMBOL)
        ).scalars().all()

        if not specs:
            return None

        strikes = sorted(set(specs))
        return min(strikes, key=lambda s: abs(s - ref_price))

    # ------------------------------------------------------------------
    # Phase 7.24.8C: Rate-limited concurrent processing
    # ------------------------------------------------------------------

    async def _run_options_rate_limited(
        self,
        result: BackfillResult,
        remaining: list[ContractSpec],
    ) -> None:
        """Process instruments with the global rate limiter.

        Architecture:
          - The ``GlobalRateLimiter`` gates both concurrency (semaphore)
            and request rate (pacing timer).
          - Each worker calls ``acquire()`` before the API request and
            ``release()`` after.
          - On 429 the limiter enters global cooldown; on success it
            gradually widens the window.
          - Each instrument task owns its OWN Session (independent
            transaction boundary): a database failure in one instrument
            poisons and rolls back only that instrument's work, never
            another instrument's transaction or the orchestrator's own
            session used for discovery and the final ingestion log.
        """
        lock = asyncio.Lock()  # Protects shared result counters
        progress = [0]
        total = len(remaining)
        limiter = self._rate_limiter
        # Session isolation contract: every concurrent instrument task opens
        # its own Session. An explicit session_factory from the caller wins;
        # otherwise one is derived from this session's bind so existing
        # direct/CLI callers get isolation without any code change.
        task_session_factory = self._session_factory or sessionmaker(
            bind=self.db.get_bind()
        )

        async def process_one(spec: ContractSpec) -> None:
            ik = spec.instrument_key
            # Day 48 evidence contract (Finding 7): counts are declared on
            # this attempt's checkpoint only when the attempt genuinely
            # knows them. `fetched` becomes known once the broker returns
            # rows; `persisted` starts at 0 (nothing stored yet) and tracks
            # the stored count once persistence ran. A failure that never
            # reached the fetch, or whose stored count is unknown, declares
            # nothing rather than inventing a total or a zero remainder.
            fetched: int | None = None
            persisted: int | None = 0
            # Phase 7.24.8C: take the CONCURRENCY slot first, so no Session
            # (and no pooled connection) is opened while the task waits for a
            # turn. The pacing admission itself is taken immediately before the
            # broker fetch below (review 4841889169): pacing recorded at slot
            # admission let two instruments fetch closer together than the
            # interval whenever the RUNNING checkpoint commit in between was
            # slow. The slot is always released afterwards, even if the
            # factory below fails.
            await limiter.acquire_slot()
            try:
                # Session isolation: this task owns its OWN Session end to
                # end; a database failure below poisons (and is rolled back
                # on) ONLY this Session, so it can never invalidate another
                # instrument's transaction or the orchestrator's session. A
                # Session that is created is always closed by the inner
                # finally; a factory failure creates none and still releases
                # the limiter slot via the outer finally.
                task_db = task_session_factory()
                try:
                    # Log progress
                    progress[0] += 1
                    if progress[0] % 10 == 0 or progress[0] == total:
                        limiter.log_status()
                        logger.info(
                            "[%d/%d] Progress (%.0f%%)",
                            progress[0],
                            total,
                            progress[0] / total * 100,
                        )

                    # Set checkpoint
                    _upsert_checkpoint(
                        task_db, PIPELINE_OPTIONS, ik,
                        status="RUNNING", run_id=self.run_id,
                    )
                    task_db.commit()

                    # Pacing admission happens HERE, at the moment of the
                    # fetch (review 4841889169), not when the concurrency slot
                    # was taken: the RUNNING checkpoint commit above can take
                    # time, and pacing recorded before it let two instruments
                    # reach the broker closer together than the interval.
                    await limiter.pace_before_fetch()

                    # Fetch candles
                    candles = await self.client.get_expired_historical_candles(
                        ik, DEFAULT_INTERVAL_API, spec.expiry, spec.expiry,
                    )

                    # Signal success to the rate limiter
                    await limiter.on_success()

                    async with lock:
                        result.api_calls += 1
                        self._api_calls += 1
                        result.rows_fetched += len(candles)
                    fetched = len(candles)

                    # Normalize and persist
                    if candles:
                        from app.services.option_candles import (
                            normalize_option_candles,
                            record_option_candles,
                        )
                        from app.services.candle_validation import validate_candle

                        normalized = normalize_option_candles(
                            candles, instrument_key=ik,
                        )
                        valid = [c for c in normalized if validate_candle(c, 0).is_valid]
                        if not valid:
                            # A non-empty broker batch whose every row was
                            # rejected is NOT an empty response. Raise so the
                            # instrument is checkpointed FAILED (with the
                            # declared total and a zero remainder) instead of
                            # COMPLETED, and stays eligible for the next run.
                            raise RejectedCandleBatch(
                                f"broker returned {len(candles)} candle(s) for "
                                f"{ik} and none passed validation"
                            )
                        try:
                            inserted = record_option_candles(task_db, valid)
                        except Exception:
                            # Rows may have been stored before the failure, so
                            # the processed count is no longer knowable: declare
                            # nothing rather than a fabricated zero.
                            persisted = None
                            raise
                        # Durability boundary: ``record_option_candles`` commits
                        # the batch it stored before returning (see
                        # app/services/option_candles.py), so these rows are
                        # already durable here and the checkpoint commit below
                        # cannot roll them back. That is precisely why the
                        # stored count is declared before that commit: if the
                        # COMPLETED checkpoint or its commit fails, the rows are
                        # still on disk and the FAILED checkpoint reports the
                        # number actually persisted — never rows that were
                        # rolled back. (The persistence step's own failure is
                        # handled below by declaring nothing: a partial batch is
                        # not knowable.)
                        persisted = inserted

                        async with lock:
                            result.rows_inserted += inserted

                        # A batch is complete only when every row the broker
                        # returned validated AND was stored. The stored rows are
                        # kept, but a truncated or partly rejected batch used to
                        # be checkpointed COMPLETED with items_processed <
                        # items_total, so the manifest reported COMPLETE with no
                        # missing rows and a normal run skipped the instrument
                        # (review 4853428080). PARTIAL declares the shortfall and
                        # keeps the instrument eligible for the next run.
                        batch_total = len(candles)
                        shortfall = batch_total - inserted
                        if shortfall > 0:
                            # A shortfall is not an exception here, so nothing
                            # else records it: without this entry the options
                            # stage reports SUCCESS and the queue marks the
                            # job complete instead of retrying the missing
                            # rows (review 4854721603). The checkpoint below
                            # also declares PARTIAL, so the instrument stays
                            # eligible on the next run.
                            async with lock:
                                result.errors.append(
                                    f"{ik}: PARTIAL broker batch incomplete: "
                                    f"{len(valid)} of {batch_total} row(s) "
                                    f"valid, {inserted} stored"
                                )
                        _upsert_checkpoint(
                            task_db, PIPELINE_OPTIONS, ik,
                            status="COMPLETED" if shortfall <= 0 else "PARTIAL",
                            run_id=self.run_id,
                            items_processed=inserted,
                            items_total=batch_total,
                            error_message=(
                                None
                                if shortfall <= 0
                                else (
                                    "broker batch incomplete: "
                                    f"{len(valid)} of {batch_total} row(s) "
                                    f"valid, {inserted} stored"
                                )
                            ),
                        )
                    else:
                        _upsert_checkpoint(
                            task_db, PIPELINE_OPTIONS, ik,
                            status="COMPLETED", run_id=self.run_id,
                            items_processed=0,
                            items_total=0,
                        )

                    task_db.commit()
                    await limiter.mark_instrument_done()

                except UpstoxAuthenticationError:
                    # 401 is never retried; instrument stays FAILED. The fetch
                    # never returned, so no total is declared unless this
                    # attempt genuinely learned one. Roll back THIS task's
                    # session first so its failure checkpoint is writable even
                    # after a partial write; no other session is touched.
                    task_db.rollback()
                    _upsert_checkpoint(
                        task_db, PIPELINE_OPTIONS, ik,
                        status="FAILED", run_id=self.run_id,
                        error_message="Authentication expired",
                        **_declared_progress(fetched, persisted),
                    )
                    task_db.commit()
                    raise

                except UpstoxRateLimitError as e:
                    # Phase 7.24.8C: 429 goes through the global rate limiter,
                    # NOT the instrument failure path.  The instrument remains
                    # PENDING for retry on the next run.
                    await limiter.on_429(retry_after=e.retry_after)

                    async with lock:
                        result.errors.append(f"{ik}: 429 rate limit")

                    # Mark as PENDING (not FAILED) so checkpoint/resume retries it
                    task_db.rollback()
                    _upsert_checkpoint(
                        task_db, PIPELINE_OPTIONS, ik,
                        status="PENDING", run_id=self.run_id,
                        error_message=f"Rate limited (will retry): {e.message}",
                        **_declared_progress(fetched, persisted),
                    )
                    task_db.commit()
                    logger.warning("Instrument %s rate-limited (will retry)", ik)

                except Exception as e:
                    await limiter.on_error()

                    async with lock:
                        result.errors.append(f"{ik}: {e}")

                    # Clear THIS instrument's poisoned transaction first (the
                    # failure may have been a database error), so its failure
                    # checkpoint can still be written. Only this task's own
                    # session is rolled back — other instruments' transactions
                    # and the orchestrator's session are unaffected.
                    task_db.rollback()
                    _upsert_checkpoint(
                        task_db, PIPELINE_OPTIONS, ik,
                        status="FAILED", run_id=self.run_id,
                        error_message=str(e)[:500],
                        **_declared_progress(fetched, persisted),
                    )
                    task_db.commit()
                    logger.warning("Instrument %s failed: %s", ik, e)

                finally:
                    # Always close this instrument's Session (rolling back
                    # anything left open).
                    task_db.close()
            finally:
                # Always release the semaphore slot acquired above.
                limiter.release()

        # Launch all tasks — rate limiter gates concurrency and pacing
        tasks = [process_one(spec) for spec in remaining]
        gathered = await asyncio.gather(*tasks, return_exceptions=True)

        # Cancellation must propagate, never be classified as an instrument
        # failure: the caller's shutdown/cancel semantics are preserved.
        for exc in gathered:
            if isinstance(exc, asyncio.CancelledError):
                raise exc

        # Phase 7.24.8C: Re-raise 401 so run_options top-level handler catches it
        for exc in gathered:
            if isinstance(exc, UpstoxAuthenticationError):
                raise exc

        # Classify every remaining task outcome against the instrument it
        # belongs to. A failure that happens BEFORE the per-instrument handler
        # (session-factory error, limiter error, an exception raised while
        # acquiring) previously vanished here, so run_options could report
        # SUCCESS with no instrument having run. Every such outcome is now an
        # options-stage error, and the limiter slot release is independent of
        # this accounting (the task's own finally already released it).
        for spec, exc in zip(remaining, gathered):
            if isinstance(exc, BaseException):
                result.errors.append(
                    f"{spec.instrument_key}: {type(exc).__name__}: {exc}"
                )
                logger.warning(
                    "Instrument %s failed before its per-instrument handler: %s",
                    spec.instrument_key,
                    exc,
                )

    # ------------------------------------------------------------------
    # Backward-compat aliases
    # ------------------------------------------------------------------

    async def _run_options_sequential(
        self,
        result: BackfillResult,
        remaining: list[ContractSpec],
    ) -> None:
        """Sequential path — delegates to rate-limited path."""
        await self._run_options_rate_limited(result, remaining)

    async def _run_options_concurrent(
        self,
        result: BackfillResult,
        remaining: list[ContractSpec],
        concurrency: int,
    ) -> None:
        """Legacy concurrent path — delegates to rate-limited path."""
        await self._run_options_rate_limited(result, remaining)

    async def _maybe_reduce_concurrency(self) -> None:
        """Legacy adapter — delegates to the global rate limiter."""
        pass


# ---------------------------------------------------------------------------
# Date chunk generation
# ---------------------------------------------------------------------------

def _generate_date_chunks(
    start: date, end: date, max_days: int = CANDLE_CHUNK_DAYS,
) -> list[tuple[date, date]]:
    """Generate contiguous (from, to) date pairs, each at most max_days apart."""
    if start > end:
        return []
    chunks: list[tuple[date, date]] = []
    current = start
    from datetime import timedelta
    while current <= end:
        chunk_end = min(current + timedelta(days=max_days - 1), end)
        chunks.append((current, chunk_end))
        current = chunk_end + timedelta(days=1)
    return chunks


def _chunk_has_data(
    db: Session, symbol: str, start: date, end: date,
) -> bool:
    """Check if NIFTY candles already exist for a date range."""
    from datetime import timedelta
    start_dt = datetime.combine(start, datetime.min.time())
    end_dt = datetime.combine(end + timedelta(days=1), datetime.min.time())
    count = db.scalar(
        select(func.count(NiftyCandle.id)).where(
            NiftyCandle.symbol == symbol,
            NiftyCandle.open_time >= start_dt,
            NiftyCandle.open_time < end_dt,
        )
    ) or 0
    return count > 0
