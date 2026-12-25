"""Candle data API (Phase 7.8).

Endpoints:
  GET /candles              — query stored candles (oldest-first)
  GET /candles/count        — count stored candles
  GET /candles/coverage     — coverage report

All endpoints require canonical session authentication (X-Session-Id header
or session_id cookie).  Reads are fail-closed behind the historical data
governance read gate; authentication alone never grants access to global or
unverified-ownership datasets.  Candle data is market-data only — no broker
credentials, no trading logic, no BUY/SELL signals.

Lot-size rule:
  Candle data is pure OHLCV.  No lot_size, minimum_lot, freeze_quantity,
  or tick_size fields.  Historical contract metadata remains a separate
  pipeline (contract_metadata.py).
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db import get_db
from app.routers.deps import AuthenticatedUser, CurrentUser
from app.services import historical_data_governance as governance
from app.services.candle_coverage import generate_coverage_report
from app.services.nifty_candles import count_candles, get_candles

router = APIRouter()

# Valid intervals matching nifty_candles.VALID_INTERVALS
VALID_INTERVALS = {"1min", "3min", "5min", "15min", "30min", "1hour", "1day"}

# Maximum query range in days
MAX_QUERY_RANGE_DAYS = 365


# ---------------------------------------------------------------------------
# Governance read gate
# ---------------------------------------------------------------------------

def _require_candle_access(db: Session, user: AuthenticatedUser) -> None:
    """Fail closed unless the caller may read ``nifty_candles``.

    Authentication supplies an owner candidate only; it is never treated as
    proof of ownership and never bypasses missing enforcement.
    """
    decision = governance.authorize_read_access(
        db, ["nifty_candles"], owner_id=user.user_id,
    )
    if not decision.allowed:
        reason = "; ".join(decision.reasons) or "dataset access denied"
        raise HTTPException(
            status_code=403,
            detail=f"Historical candle reads are blocked by data governance: {reason}",
        )


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class CandleOut(BaseModel):
    """Single candle returned to the frontend."""
    id: int
    symbol: str
    interval: str
    openTime: str | None = None
    open: float
    high: float
    low: float
    close: float
    volume: float


class CandleListOut(BaseModel):
    """List of candles returned to the frontend."""
    candles: list[CandleOut]
    count: int
    symbol: str
    interval: str


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/", response_model=CandleListOut)
def list_candles(
    symbol: str = Query("NIFTY", description="Underlying symbol"),
    interval: str = Query("3min", description="Candle interval"),
    limit: int = Query(500, ge=1, le=10000, description="Max candles"),
    since: str | None = Query(None, description="Start time (ISO-8601)"),
    until: str | None = Query(None, description="End time (ISO-8601)"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """GET /candles — Query stored candles (oldest-first)."""
    # Validate interval and timestamps before any data access
    if interval not in VALID_INTERVALS:
        raise HTTPException(status_code=400, detail=f"Invalid interval '{interval}'. Valid: {sorted(VALID_INTERVALS)}")

    since_dt = _parse_timestamp(since, "since")
    until_dt = _parse_timestamp(until, "until")

    _require_candle_access(db, user)

    candles = get_candles(
        db,
        symbol=symbol.upper(),
        interval=interval,
        limit=limit,
        since=since_dt,
        until=until_dt,
    )

    return CandleListOut(
        candles=[CandleOut(**c) for c in candles],
        count=len(candles),
        symbol=symbol.upper(),
        interval=interval,
    )


@router.get("/count")
def candle_count(
    symbol: str = Query("NIFTY", description="Underlying symbol"),
    interval: str = Query("3min", description="Candle interval"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """GET /candles/count — Count stored candles."""
    if interval not in VALID_INTERVALS:
        raise HTTPException(status_code=400, detail=f"Invalid interval '{interval}'. Valid: {sorted(VALID_INTERVALS)}")

    _require_candle_access(db, user)

    return {"count": count_candles(db, symbol=symbol.upper(), interval=interval)}


@router.get("/coverage")
def candle_coverage(
    symbol: str = Query("NIFTY", description="Underlying symbol"),
    interval: str = Query("3min", description="Candle interval"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """GET /candles/coverage — Data coverage report."""
    if interval not in VALID_INTERVALS:
        raise HTTPException(status_code=400, detail=f"Invalid interval '{interval}'. Valid: {sorted(VALID_INTERVALS)}")

    _require_candle_access(db, user)

    return generate_coverage_report(db, symbol=symbol.upper(), interval=interval)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_timestamp(value: str | None, name: str) -> datetime | None:
    """Parse an ISO-8601 timestamp string, raising 400 on invalid input."""
    if value is None:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # Strip timezone for SQLite comparison (SQLite stores naive UTC)
        return dt.replace(tzinfo=None)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid '{name}' timestamp") from exc
