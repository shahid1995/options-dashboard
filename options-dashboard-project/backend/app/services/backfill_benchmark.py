"""Backfill optimisation benchmark helpers (Phase 7.24.8A).

This module provides the measurement/diagnostic surface used by the
backfill optimisation audit tests and by local CLI tooling.  It is a
tool module — never imported by request handlers or server startup.

Design notes
------------
* Historical ATM selection here is based on the most recent NIFTY 3-minute
  candle *before* the expiry date (the pre-expiry reference price).  The
  production :class:`~app.services.backfill_orchestrator.BackfillOrchestrator`
  uses the expiry-day opening candle for universe filtering; both are
  deterministic local-DB calculations and neither makes API calls.
* Every API call is optional/guarded.  Dry-run mode performs zero API calls.
* These helpers treat the database as local and isolated; they never touch
  broker credentials or session state.
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import ContractSpec, NiftyCandle
from app.services.upstox_client import (
    UpstoxAuthenticationError,
    UpstoxRateLimitError,
)

NIFTY_SYMBOL = "NIFTY"
DEFAULT_INTERVAL_STR = "3min"
DEFAULT_INTERVAL_API = "3minute"

# Rough per-instrument estimate used for universe planning only (not a
# performance claim): one instrument takes about half a second end-to-end.
_ESTIMATED_SECONDS_PER_INSTRUMENT = 0.5


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------

@dataclass
class InstrumentBenchmark:
    """Measured cost of benchmarking one option instrument."""

    instrument_key: str
    expiry: str
    strike: float
    instrument_type: str
    lot_size: int | None
    request_latency_ms: float
    candles_returned: int
    rows_inserted: int
    success: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ConcurrencyBenchmark:
    """Measured cost of fetching a set of instruments with bounded concurrency."""

    workers: int
    total_requests: int
    successful_requests: int
    rate_limit_429: int
    average_latency_ms: float
    p95_latency_ms: float
    candles_per_sec: float
    instruments_per_sec: float
    total_elapsed_sec: float
    auth_failures_401: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DatabaseWriteBenchmark:
    """Timing breakdown for persisting one instrument's candles."""

    api_time_ms: float
    processing_time_ms: float
    db_insert_time_ms: float
    db_commit_time_ms: float
    checkpoint_time_ms: float
    total_time_ms: float
    candles_count: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Universe selection
# ---------------------------------------------------------------------------

def calculate_historical_atm(db: Session, expiry: str) -> float | None:
    """Return the historical ATM strike (nearest to the pre-expiry price).

    Uses the latest local NIFTY 3-minute candle with ``open_time`` strictly
    before the expiry date.  Returns ``None`` when the expiry is malformed,
    no pre-expiry NIFTY candle exists, or no contract specs exist for the
    expiry.  Zero API calls.
    """
    try:
        exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None

    expiry_midnight = datetime.combine(exp_date, datetime.min.time())

    nifty_row = db.execute(
        select(NiftyCandle.open)
        .where(NiftyCandle.symbol == NIFTY_SYMBOL)
        .where(NiftyCandle.interval == DEFAULT_INTERVAL_STR)
        .where(NiftyCandle.open_time < expiry_midnight)
        .order_by(NiftyCandle.open_time.desc())
        .limit(1)
    ).first()
    if not nifty_row:
        return None

    ref_price = float(nifty_row[0])

    strikes = db.execute(
        select(ContractSpec.strike_price)
        .where(ContractSpec.expiry == expiry)
        .where(ContractSpec.underlying == NIFTY_SYMBOL)
    ).scalars().all()
    if not strikes:
        return None

    unique_strikes = sorted(set(strikes))
    return min(unique_strikes, key=lambda s: abs(s - ref_price))


def calculate_universe_size(
    db: Session,
    offset: int = 5,
    *,
    expiry: str | None = None,
) -> dict[str, Any]:
    """Estimate the ATM ± ``offset`` instrument universe from local data.

    Returns a dict with ``offset``, ``total_instruments`` (selected count),
    ``total_available``, ``percentage`` (<= 100) and
    ``estimated_time_minutes`` (> 0 when the universe is non-empty).
    """
    offset = max(0, int(offset))

    total_stmt = select(ContractSpec).where(
        ContractSpec.underlying == NIFTY_SYMBOL
    )
    if expiry:
        total_stmt = total_stmt.where(ContractSpec.expiry == expiry)
    all_specs = db.execute(total_stmt).scalars().all()
    total_available = len(all_specs)

    expiry_specs: dict[str, list[ContractSpec]] = {}
    for spec in all_specs:
        expiry_specs.setdefault(spec.expiry, []).append(spec)

    selected_count = 0
    for exp, specs in sorted(expiry_specs.items()):
        atm = calculate_historical_atm(db, exp)
        if atm is None:
            continue
        strikes = sorted(set(s.strike_price for s in specs))
        if not strikes:
            continue
        atm_index = min(
            range(len(strikes)),
            key=lambda i, _s=strikes, _atm=atm: abs(_s[i] - _atm),
        )
        low = max(0, atm_index - offset)
        high = min(len(strikes) - 1, atm_index + offset)
        range_strikes = set(strikes[low:high + 1])
        selected_count += sum(1 for s in specs if s.strike_price in range_strikes)

    percentage = (
        min(100.0, round(selected_count / total_available * 100.0, 2))
        if total_available
        else 0.0
    )
    estimated_seconds = selected_count * _ESTIMATED_SECONDS_PER_INSTRUMENT
    estimated_minutes = (
        max(round(estimated_seconds / 60.0, 4), 0.0001)
        if selected_count
        else 0.0
    )

    return {
        "offset": offset,
        "total_instruments": selected_count,
        "total_available": total_available,
        "percentage": percentage,
        "estimated_time_minutes": estimated_minutes,
    }


def get_representative_instruments(
    db: Session,
    limit: int = 10,
) -> list[ContractSpec]:
    """Return a unique, representative sample of NIFTY contract specs.

    Instruments are selected round-robin across expiries and both option
    types so a small benchmark sample exercises varied contracts without
    duplicates.  Deterministic and zero API calls.
    """
    limit = max(0, int(limit))
    if limit == 0:
        return []

    specs = db.execute(
        select(ContractSpec)
        .where(ContractSpec.underlying == NIFTY_SYMBOL)
        .order_by(
            ContractSpec.expiry.asc(),
            ContractSpec.instrument_type.asc(),
            ContractSpec.strike_price.asc(),
            ContractSpec.instrument_key.asc(),
        )
    ).scalars().all()

    by_expiry: dict[str, list[ContractSpec]] = {}
    for spec in specs:
        by_expiry.setdefault(spec.expiry, []).append(spec)

    selected: list[ContractSpec] = []
    seen_keys: set[str] = set()
    cursor = 0
    ordered_expiries = sorted(by_expiry)
    while len(selected) < limit:
        added_any = False
        for exp in ordered_expiries:
            group = by_expiry[exp]
            if cursor >= len(group):
                continue
            spec = group[cursor]
            added_any = True
            if spec.instrument_key not in seen_keys:
                seen_keys.add(spec.instrument_key)
                selected.append(spec)
                if len(selected) >= limit:
                    break
        if not added_any:
            break
        cursor += 1
    return selected


# ---------------------------------------------------------------------------
# Benchmarks
# ---------------------------------------------------------------------------

async def benchmark_single_instrument(
    client: Any,
    db: Session,
    spec: ContractSpec,
    dry_run: bool = False,
) -> InstrumentBenchmark:
    """Fetch one instrument once and report timing/candle count.

    With ``dry_run=True`` no API call is made and no data is written.
    """
    if dry_run:
        return InstrumentBenchmark(
            instrument_key=spec.instrument_key,
            expiry=spec.expiry,
            strike=spec.strike_price,
            instrument_type=spec.instrument_type,
            lot_size=spec.lot_size,
            request_latency_ms=0.0,
            candles_returned=0,
            rows_inserted=0,
            success=True,
        )

    start = time.perf_counter()
    success = False
    candles_count = 0
    try:
        candles = await client.get_expired_historical_candles(
            spec.instrument_key,
            DEFAULT_INTERVAL_API,
            spec.expiry,
            spec.expiry,
        )
        if isinstance(candles, list):
            candles_count = len(candles)
        success = True
    except Exception:  # pylint: disable=broad-exception-caught  # benchmark records failures instead of aborting
        success = False
    latency_ms = (time.perf_counter() - start) * 1000.0

    return InstrumentBenchmark(
        instrument_key=spec.instrument_key,
        expiry=spec.expiry,
        strike=spec.strike_price,
        instrument_type=spec.instrument_type,
        lot_size=spec.lot_size,
        request_latency_ms=round(latency_ms, 2),
        candles_returned=candles_count,
        rows_inserted=0,
        success=success,
    )


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[index]


async def benchmark_concurrency(
    client: Any,
    db: Session,
    instruments: list[ContractSpec],
    concurrency: int = 2,
    *,
    dry_run: bool = False,
) -> ConcurrencyBenchmark:
    """Fetch ``instruments`` with at most ``concurrency`` in flight.

    Rate-limit (429) and authentication (401) failures are counted rather
    than raised, so one bad response never aborts the benchmark.  Failures
    are isolated per instrument.
    """
    workers = max(1, int(concurrency))
    total_requests = len(instruments)
    if dry_run or not instruments:
        return ConcurrencyBenchmark(
            workers=workers,
            total_requests=total_requests,
            successful_requests=0,
            rate_limit_429=0,
            average_latency_ms=0.0,
            p95_latency_ms=0.0,
            candles_per_sec=0.0,
            instruments_per_sec=0.0,
            total_elapsed_sec=0.0,
        )

    semaphore = asyncio.Semaphore(workers)
    latencies_ms: list[float] = []
    counters = {
        "successful": 0,
        "rate_limit_429": 0,
        "auth_failures_401": 0,
        "candles": 0,
    }

    async def run_one(spec: ContractSpec) -> None:
        async with semaphore:
            start = time.perf_counter()
            try:
                candles = await client.get_expired_historical_candles(
                    spec.instrument_key,
                    DEFAULT_INTERVAL_API,
                    spec.expiry,
                    spec.expiry,
                )
                counters["successful"] += 1
                if isinstance(candles, list):
                    counters["candles"] += len(candles)
            except UpstoxRateLimitError:
                counters["rate_limit_429"] += 1
            except UpstoxAuthenticationError:
                counters["auth_failures_401"] += 1
            except Exception:  # pylint: disable=broad-exception-caught  # failure isolation per instrument
                pass
            finally:
                latencies_ms.append((time.perf_counter() - start) * 1000.0)

    start_all = time.perf_counter()
    await asyncio.gather(*(run_one(spec) for spec in instruments))
    elapsed = time.perf_counter() - start_all

    average_latency = (
        sum(latencies_ms) / len(latencies_ms) if latencies_ms else 0.0
    )
    return ConcurrencyBenchmark(
        workers=workers,
        total_requests=total_requests,
        successful_requests=counters["successful"],
        rate_limit_429=counters["rate_limit_429"],
        average_latency_ms=round(average_latency, 2),
        p95_latency_ms=round(_p95(latencies_ms), 2),
        candles_per_sec=round(
            counters["candles"] / elapsed if elapsed > 0 else 0.0, 2
        ),
        instruments_per_sec=round(
            counters["successful"] / elapsed if elapsed > 0 else 0.0, 2
        ),
        total_elapsed_sec=round(elapsed, 4),
        auth_failures_401=counters["auth_failures_401"],
    )


def benchmark_db_write(
    db: Session,
    spec: ContractSpec | str,
    raw_candles: list[list],
    *,
    api_time_ms: float = 0.0,
    interval: str = DEFAULT_INTERVAL_STR,
) -> DatabaseWriteBenchmark:
    """Measure normalization + persistence cost for one instrument's candles.

    Commits once for the candle batch and once for the checkpoint so the
    timings reflect independent transaction boundaries.
    """
    from app.services.backfill_orchestrator import (
        PIPELINE_OPTIONS,
        _upsert_checkpoint,
    )
    from app.services.candle_validation import validate_candle
    from app.services.option_candles import (
        normalize_option_candles,
        record_option_candles,
    )

    instrument_key = getattr(spec, "instrument_key", str(spec))

    t0 = time.perf_counter()
    normalized = normalize_option_candles(
        raw_candles or [], instrument_key=instrument_key, interval=interval
    )
    valid = [c for c in normalized if validate_candle(c, 0).is_valid]
    processing_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    inserted = record_option_candles(db, valid)
    insert_ms = (time.perf_counter() - t1) * 1000.0

    t2 = time.perf_counter()
    db.commit()
    commit_ms = (time.perf_counter() - t2) * 1000.0

    t3 = time.perf_counter()
    try:
        _upsert_checkpoint(
            db,
            PIPELINE_OPTIONS,
            instrument_key,
            status="COMPLETED",
            items_processed=inserted,
            items_total=len(raw_candles or []),
        )
        db.commit()
    except Exception:  # pylint: disable=broad-exception-caught  # checkpoint failure must not hide timing
        db.rollback()
    checkpoint_ms = (time.perf_counter() - t3) * 1000.0

    total_ms = (
        float(api_time_ms)
        + processing_ms
        + insert_ms
        + commit_ms
        + checkpoint_ms
    )
    return DatabaseWriteBenchmark(
        api_time_ms=round(float(api_time_ms), 2),
        processing_time_ms=round(processing_ms, 2),
        db_insert_time_ms=round(insert_ms, 2),
        db_commit_time_ms=round(commit_ms, 2),
        checkpoint_time_ms=round(checkpoint_ms, 2),
        total_time_ms=round(total_ms, 2),
        candles_count=len(raw_candles or []),
    )


async def benchmark_date_range_efficiency(
    client: Any,
    db: Session,
    spec: ContractSpec,
    *,
    lookback_days: int = 90,
    interval: str = DEFAULT_INTERVAL_API,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Compare one wide request against the bounded chunked plan.

    Returns a summary dict; provider errors are recorded per strategy and
    never raised.  With ``dry_run=True`` no API calls are made.
    """
    from app.services.candle_range import build_contract_candle_plan

    try:
        exp_date = date.fromisoformat(spec.expiry[:10])
    except (ValueError, TypeError):
        return {
            "instrument_key": spec.instrument_key,
            "chunks": 0,
            "dry_run": dry_run,
            "wide": None,
            "chunked": None,
        }

    plan = build_contract_candle_plan(
        exp_date, interval=interval, lookback_days=lookback_days
    )
    if dry_run:
        return {
            "instrument_key": spec.instrument_key,
            "chunks": len(plan),
            "dry_run": True,
            "wide": None,
            "chunked": None,
        }

    start_date = (exp_date - timedelta(days=lookback_days)).isoformat()
    expiry_iso = exp_date.isoformat()

    async def _timed_call(to_date: str, from_date: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            candles = await client.get_expired_historical_candles(
                spec.instrument_key, interval, to_date, from_date
            )
            return {
                "ok": True,
                "elapsed_sec": round(time.perf_counter() - t0, 4),
                "candles": len(candles) if isinstance(candles, list) else 0,
            }
        except UpstoxRateLimitError as exc:
            return {
                "ok": False,
                "error": "rate_limited",
                "retry_after": getattr(exc, "retry_after", None),
                "elapsed_sec": round(time.perf_counter() - t0, 4),
            }
        except UpstoxAuthenticationError:
            return {
                "ok": False,
                "error": "auth_failed",
                "elapsed_sec": round(time.perf_counter() - t0, 4),
            }
        except Exception as exc:  # pylint: disable=broad-exception-caught  # benchmark must report not crash
            return {
                "ok": False,
                "error": type(exc).__name__,
                "elapsed_sec": round(time.perf_counter() - t0, 4),
            }

    wide = await _timed_call(expiry_iso, start_date)

    chunk_results = []
    for chunk in plan:
        chunk_results.append(await _timed_call(chunk.to_iso, chunk.from_iso))

    chunked_ok = [r for r in chunk_results if r.get("ok")]
    chunked = {
        "ok": len(chunked_ok) == len(chunk_results),
        "requests": len(chunk_results),
        "successful_requests": len(chunked_ok),
        "elapsed_sec": round(
            sum(r.get("elapsed_sec", 0.0) for r in chunk_results), 4
        ),
        "candles": sum(r.get("candles", 0) for r in chunked_ok),
    }
    return {
        "instrument_key": spec.instrument_key,
        "chunks": len(plan),
        "dry_run": False,
        "wide": wide,
        "chunked": chunked,
    }


__all__ = [
    "InstrumentBenchmark",
    "ConcurrencyBenchmark",
    "DatabaseWriteBenchmark",
    "calculate_historical_atm",
    "calculate_universe_size",
    "get_representative_instruments",
    "benchmark_single_instrument",
    "benchmark_concurrency",
    "benchmark_db_write",
    "benchmark_date_range_efficiency",
]
