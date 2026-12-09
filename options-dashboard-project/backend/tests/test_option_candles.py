"""Phase 7.13 -- Comprehensive tests for OptionCandle persistence layer.

Tests the OptionCandle model, normalization, persistence, idempotency,
and query helpers using synthetic/fixture data only.  No live API calls.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import OptionCandle, ContractSpec
from app.services.option_candles import (
    normalize_option_candle,
    normalize_option_candles,
    record_option_candles,
    count_option_candles,
    get_option_candles,
    get_distinct_instruments,
)
from app.services.contract_metadata import upsert_contract_spec, SOURCE_UPSTOX_EXPIRED


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


# Synthetic contract specs
CONTRACT_PE_2024 = {
    "instrument_key": "NSE_FO|48891|31-10-2024",
    "underlying": "NIFTY",
    "underlying_key": "NSE_INDEX|Nifty 50",
    "expiry": "2024-10-31",
    "strike_price": 22250.0,
    "instrument_type": "PE",
    "lot_size": 25,
    "minimum_lot": 25,
    "freeze_quantity": 1800,
    "tick_size": 5.0,
    "trading_symbol": "NIFTY 22250 PE 31 OCT 24",
    "segment": "NSE_FO",
    "exchange": "NSE",
    "weekly": False,
    "source": "UPSTOX_EXPIRED",
    "source_reference": "EXPIRED_INSTRUMENTS/NIFTY/2024-10-31",
    "fetched_at": datetime.now(timezone.utc),
}

CONTRACT_CE_2025 = {
    "instrument_key": "NSE_FO|47982|17-04-2025",
    "underlying": "NIFTY",
    "underlying_key": "NSE_INDEX|Nifty 50",
    "expiry": "2025-04-17",
    "strike_price": 20400.0,
    "instrument_type": "CE",
    "lot_size": 75,
    "minimum_lot": 75,
    "freeze_quantity": 1800,
    "tick_size": 5.0,
    "trading_symbol": "NIFTY 20400 CE 17 APR 25",
    "segment": "NSE_FO",
    "exchange": "NSE",
    "weekly": False,
    "source": "UPSTOX_EXPIRED",
    "source_reference": "EXPIRED_INSTRUMENTS/NIFTY/2025-04-17",
    "fetched_at": datetime.now(timezone.utc),
}


# ---------------------------------------------------------------------------
# Normalization tests
# ---------------------------------------------------------------------------

class TestNormalizeOptionCandle:
    def test_basic_normalization(self):
        """Convert raw Upstox candle array to normalized dict."""
        raw = [
            "2024-10-31T09:15:00+05:30",
            897.05, 899.0, 894.2, 896.3,
            2075, 325300,
        ]
        result = normalize_option_candle(raw, "NSE_FO|48891|31-10-2024")

        assert result is not None
        assert result["instrument_key"] == "NSE_FO|48891|31-10-2024"
        assert result["interval"] == "3min"
        assert result["open"] == 897.05
        assert result["high"] == 899.0
        assert result["low"] == 894.2
        assert result["close"] == 896.3
        assert result["volume"] == 2075.0
        assert result["open_interest"] == 325300.0
        # Phase 7.24.4: timestamps are naive IST, no Z suffix
        assert "2024-10-31T09:15:00" == result["openTime"]

    def test_timestamp_normalized_to_utc(self):
        """IST timestamp is converted to naive IST (Phase 7.24.4)."""
        raw = ["2024-10-31T09:15:00+05:30", 100.0, 105.0, 95.0, 102.0, 1000, 50000]
        result = normalize_option_candle(raw, "TEST_KEY")

        # 09:15 IST → 09:15 naive IST (Phase 7.24.4)
        assert result["openTime"] == "2024-10-31T09:15:00"

    def test_oi_preserved(self):
        """Open interest is preserved, not discarded like in index candles."""
        raw = ["2024-10-31T09:15:00+05:30", 100.0, 105.0, 95.0, 102.0, 1000, 999999]
        result = normalize_option_candle(raw, "TEST_KEY")

        assert result["open_interest"] == 999999.0

    def test_returns_none_for_too_few_fields(self):
        """Raw candle with < 7 elements returns None."""
        raw = ["2024-10-31T09:15:00+05:30", 100.0, 105.0, 95.0, 102.0, 1000]
        result = normalize_option_candle(raw, "TEST_KEY")
        assert result is None

    def test_returns_none_for_non_numeric_price(self):
        """Raw candle with non-numeric price returns None."""
        raw = ["2024-10-31T09:15:00+05:30", "bad", 105.0, 95.0, 102.0, 1000, 50000]
        result = normalize_option_candle(raw, "TEST_KEY")
        assert result is None

    def test_returns_none_for_invalid_timestamp(self):
        """Raw candle with unparseable timestamp returns None."""
        raw = ["not-a-timestamp", 100.0, 105.0, 95.0, 102.0, 1000, 50000]
        result = normalize_option_candle(raw, "TEST_KEY")
        assert result is None

    def test_custom_interval(self):
        """Custom interval is preserved."""
        raw = ["2024-10-31T09:15:00+05:30", 100.0, 105.0, 95.0, 102.0, 1000, 50000]
        result = normalize_option_candle(raw, "TEST_KEY", interval="5min")
        assert result["interval"] == "5min"

    def test_batch_normalization(self):
        """Batch normalization processes multiple candles."""
        raw_candles = [
            ["2024-10-31T09:15:00+05:30", 100.0, 105.0, 95.0, 102.0, 1000, 50000],
            ["2024-10-31T09:18:00+05:30", 102.0, 108.0, 100.0, 106.0, 1200, 51000],
            ["2024-10-31T09:21:00+05:30", 106.0, 110.0, 104.0, 108.0, 900, 52000],
        ]
        results = normalize_option_candles(raw_candles, "TEST_KEY")

        assert len(results) == 3
        assert results[0]["open"] == 100.0
        assert results[2]["open_interest"] == 52000.0

    def test_batch_drops_invalid(self):
        """Batch normalization drops invalid candles."""
        raw_candles = [
            ["2024-10-31T09:15:00+05:30", 100.0, 105.0, 95.0, 102.0, 1000, 50000],
            ["bad-timestamp", 100.0, 105.0, 95.0, 102.0, 1000, 50000],
            ["2024-10-31T09:21:00+05:30", 106.0, 110.0, 104.0, 108.0, 900, 52000],
        ]
        results = normalize_option_candles(raw_candles, "TEST_KEY")
        assert len(results) == 2

    def test_empty_batch(self):
        """Empty batch returns empty list."""
        results = normalize_option_candles([], "TEST_KEY")
        assert results == []


# ---------------------------------------------------------------------------
# Persistence tests
# ---------------------------------------------------------------------------

class TestRecordOptionCandles:
    def test_basic_insert(self, db):
        """Insert a single candle and read it back."""
        candle = {
            "instrument_key": "NSE_FO|48891|31-10-2024",
            "interval": "3min",
            "openTime": "2024-10-31T09:15:00",
            "open": 897.05,
            "high": 899.0,
            "low": 894.2,
            "close": 896.3,
            "volume": 2075.0,
            "open_interest": 325300.0,
        }
        stored = record_option_candles(db, [candle])
        assert stored == 1

        count = count_option_candles(db)
        assert count == 1

    def test_batch_insert(self, db):
        """Insert multiple candles in one batch."""
        candles = [
            {
                "instrument_key": "NSE_FO|48891|31-10-2024",
                "interval": "3min",
                "openTime": f"2024-10-31T03:{45 + i * 3:02d}:00Z",
                "open": 100.0 + i,
                "high": 105.0 + i,
                "low": 95.0 + i,
                "close": 102.0 + i,
                "volume": 1000.0 + i * 100,
                "open_interest": 50000.0 + i * 1000,
            }
            for i in range(5)
        ]
        stored = record_option_candles(db, candles)
        assert stored == 5
        assert count_option_candles(db) == 5

    def test_idempotent_insert(self, db):
        """Same candle inserted twice does not create duplicate."""
        candle = {
            "instrument_key": "NSE_FO|48891|31-10-2024",
            "interval": "3min",
            "openTime": "2024-10-31T09:15:00",
            "open": 897.05,
            "high": 899.0,
            "low": 894.2,
            "close": 896.3,
            "volume": 2075.0,
            "open_interest": 325300.0,
        }
        stored1 = record_option_candles(db, [candle])
        stored2 = record_option_candles(db, [candle])

        assert stored1 == 1
        assert stored2 == 1  # upsert counts as stored
        assert count_option_candles(db) == 1  # but no duplicate

    def test_same_batch_twice(self, db):
        """Running the same batch twice does not create duplicates."""
        candles = [
            {
                "instrument_key": "NSE_FO|48891|31-10-2024",
                "interval": "3min",
                "openTime": f"2024-10-31T03:{45 + i * 3:02d}:00Z",
                "open": 100.0 + i,
                "high": 105.0 + i,
                "low": 95.0 + i,
                "close": 102.0 + i,
                "volume": 1000.0,
                "open_interest": 50000.0,
            }
            for i in range(3)
        ]
        record_option_candles(db, candles)
        record_option_candles(db, candles)

        assert count_option_candles(db) == 3  # no duplicates

    def test_different_instruments_same_timestamp(self, db):
        """Different instrument_keys at the same time are separate records."""
        ts = "2024-10-31T09:15:00"
        c1 = {
            "instrument_key": "NSE_FO|48891|31-10-2024",
            "interval": "3min", "openTime": ts,
            "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
            "volume": 1000.0, "open_interest": 50000.0,
        }
        c2 = {
            "instrument_key": "NSE_FO|47982|17-04-2025",
            "interval": "3min", "openTime": ts,
            "open": 200.0, "high": 205.0, "low": 195.0, "close": 202.0,
            "volume": 2000.0, "open_interest": 60000.0,
        }
        stored = record_option_candles(db, [c1, c2])
        assert stored == 2
        assert count_option_candles(db) == 2

    def test_different_intervals_same_instrument(self, db):
        """Different intervals at the same time are separate records."""
        ts = "2024-10-31T09:15:00"
        c1 = {
            "instrument_key": "NSE_FO|48891|31-10-2024",
            "interval": "3min", "openTime": ts,
            "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
            "volume": 1000.0, "open_interest": 50000.0,
        }
        c2 = {
            "instrument_key": "NSE_FO|48891|31-10-2024",
            "interval": "5min", "openTime": ts,
            "open": 100.0, "high": 106.0, "low": 94.0, "close": 103.0,
            "volume": 1500.0, "open_interest": 51000.0,
        }
        stored = record_option_candles(db, [c1, c2])
        assert stored == 2
        assert count_option_candles(db) == 2

    def test_ce_pe_coexistence(self, db):
        """CE and PE for the same strike/expiry coexist."""
        ts = "2024-10-31T09:15:00"
        ce = {
            "instrument_key": "NSE_FO|48890|31-10-2024",
            "interval": "3min", "openTime": ts,
            "open": 150.0, "high": 155.0, "low": 145.0, "close": 152.0,
            "volume": 3000.0, "open_interest": 70000.0,
        }
        pe = {
            "instrument_key": "NSE_FO|48891|31-10-2024",
            "interval": "3min", "openTime": ts,
            "open": 897.05, "high": 899.0, "low": 894.2, "close": 896.3,
            "volume": 2075.0, "open_interest": 325300.0,
        }
        stored = record_option_candles(db, [ce, pe])
        assert stored == 2
        assert count_option_candles(db) == 2

    def test_empty_batch(self, db):
        """Empty batch returns 0."""
        stored = record_option_candles(db, [])
        assert stored == 0
        assert count_option_candles(db) == 0

    def test_malformed_record_skipped(self, db):
        """Malformed records are skipped without affecting valid ones."""
        good = {
            "instrument_key": "NSE_FO|48891|31-10-2024",
            "interval": "3min",
            "openTime": "2024-10-31T09:15:00",
            "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
            "volume": 1000.0, "open_interest": 50000.0,
        }
        bad = {"instrument_key": "", "interval": "3min"}  # missing everything
        bad2 = {
            "instrument_key": "X",
            "interval": "INVALID_INTERVAL",
            "openTime": "2024-10-31T09:15:00",
            "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
            "volume": 1000.0, "open_interest": 50000.0,
        }
        stored = record_option_candles(db, [good, bad, bad2])
        assert stored == 1
        assert count_option_candles(db) == 1

    def test_z_suffix_timestamp_parsed(self, db):
        """Timestamp is correctly parsed as naive IST (Phase 7.24.4)."""
        candle = {
            "instrument_key": "TEST",
            "interval": "3min",
            "openTime": "2024-10-31T09:15:00",  # naive IST
            "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
            "volume": 1000.0, "open_interest": 50000.0,
        }
        record_option_candles(db, [candle])

        row = db.execute(select(OptionCandle)).scalar_one()
        # Phase 7.24.4: naive IST, not UTC
        assert row.open_time == datetime(2024, 10, 31, 9, 15)

    def test_oi_preserved_exactly(self, db):
        """Open interest is stored exactly as provided."""
        candle = {
            "instrument_key": "TEST",
            "interval": "3min",
            "openTime": "2024-10-31T09:15:00",
            "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
            "volume": 2075.0, "open_interest": 325300.0,
        }
        record_option_candles(db, [candle])

        row = db.execute(select(OptionCandle)).scalar_one()
        assert row.open_interest == 325300.0
        assert row.volume == 2075.0


# ---------------------------------------------------------------------------
# Lot-size coexistence tests
# ---------------------------------------------------------------------------

class TestLotSizeCoexistence:
    def test_different_lot_sizes_through_instrument_key(self, db):
        """Different lot sizes coexist via instrument_key identity."""
        upsert_contract_spec(db, CONTRACT_PE_2024, source=SOURCE_UPSTOX_EXPIRED)
        upsert_contract_spec(db, CONTRACT_CE_2025, source=SOURCE_UPSTOX_EXPIRED)

        ts1 = "2024-10-31T09:15:00"
        ts2 = "2025-04-17T09:15:00"

        c1 = {
            "instrument_key": "NSE_FO|48891|31-10-2024",
            "interval": "3min", "openTime": ts1,
            "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
            "volume": 1000.0, "open_interest": 50000.0,
        }
        c2 = {
            "instrument_key": "NSE_FO|47982|17-04-2025",
            "interval": "3min", "openTime": ts2,
            "open": 200.0, "high": 205.0, "low": 195.0, "close": 202.0,
            "volume": 2000.0, "open_interest": 60000.0,
        }
        record_option_candles(db, [c1, c2])

        # Verify lot sizes are different but coexist
        spec1 = db.execute(
            select(ContractSpec).where(ContractSpec.instrument_key == "NSE_FO|48891|31-10-2024")
        ).scalar_one()
        spec2 = db.execute(
            select(ContractSpec).where(ContractSpec.instrument_key == "NSE_FO|47982|17-04-2025")
        ).scalar_one()

        assert spec1.lot_size == 25
        assert spec2.lot_size == 75
        assert spec1.lot_size != spec2.lot_size

        # Both have candle data
        assert count_option_candles(db, "NSE_FO|48891|31-10-2024") == 1
        assert count_option_candles(db, "NSE_FO|47982|17-04-2025") == 1

    def test_candle_identity_independent_of_lot_size(self, db):
        """Candle identity does not depend on lot_size."""
        # Two candles with same timestamp, different instruments
        c1 = {
            "instrument_key": "A",
            "interval": "3min", "openTime": "2024-10-31T09:15:00",
            "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
            "volume": 1000.0, "open_interest": 50000.0,
        }
        c2 = {
            "instrument_key": "B",
            "interval": "3min", "openTime": "2024-10-31T09:15:00",
            "open": 200.0, "high": 205.0, "low": 195.0, "close": 202.0,
            "volume": 2000.0, "open_interest": 60000.0,
        }
        record_option_candles(db, [c1, c2])
        assert count_option_candles(db) == 2


# ---------------------------------------------------------------------------
# Query helper tests
# ---------------------------------------------------------------------------

class TestQueryHelpers:
    def test_get_option_candles(self, db):
        """Retrieve candles for one instrument ordered by time."""
        for i in range(5):
            candle = {
                "instrument_key": "TEST",
                "interval": "3min",
                "openTime": f"2024-10-31T03:{45 + i * 3:02d}:00Z",
                "open": 100.0 + i, "high": 105.0 + i,
                "low": 95.0 + i, "close": 102.0 + i,
                "volume": 1000.0, "open_interest": 50000.0,
            }
            record_option_candles(db, [candle])

        candles = get_option_candles(db, "TEST")
        assert len(candles) == 5
        assert candles[0]["open"] == 100.0
        assert candles[4]["open"] == 104.0

    def test_get_distinct_instruments(self, db):
        """Return distinct instrument_keys with candle data."""
        for ik in ["A", "B", "C", "A"]:
            candle = {
                "instrument_key": ik,
                "interval": "3min",
                "openTime": "2024-10-31T09:15:00",
                "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
                "volume": 1000.0, "open_interest": 50000.0,
            }
            record_option_candles(db, [candle])

        instruments = get_distinct_instruments(db)
        assert set(instruments) == {"A", "B", "C"}

    def test_count_filtered(self, db):
        """Count candles filtered by instrument_key."""
        for ik in ["A", "A", "B"]:
            candle = {
                "instrument_key": ik,
                "interval": "3min",
                "openTime": "2024-10-31T09:15:00",
                "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
                "volume": 1000.0, "open_interest": 50000.0,
            }
            record_option_candles(db, [candle])

        assert count_option_candles(db, "A") == 1  # deduplicated
        assert count_option_candles(db, "B") == 1
        assert count_option_candles(db) == 2


# ---------------------------------------------------------------------------
# Transaction safety tests
# ---------------------------------------------------------------------------

class TestTransactionSafety:
    def test_batch_is_atomic(self, db):
        """A batch of candles is committed atomically."""
        candles = [
            {
                "instrument_key": "TEST",
                "interval": "3min",
                "openTime": f"2024-10-31T03:{45 + i * 3:02d}:00Z",
                "open": 100.0 + i, "high": 105.0 + i,
                "low": 95.0 + i, "close": 102.0 + i,
                "volume": 1000.0, "open_interest": 50000.0,
            }
            for i in range(3)
        ]
        stored = record_option_candles(db, candles)
        assert stored == 3

        # Verify all committed
        count = count_option_candles(db)
        assert count == 3


# ---------------------------------------------------------------------------
# Review 4854721587 — count is published only after a durable commit
# ---------------------------------------------------------------------------

def _candle(open_time, **over):
    c = {
        "instrument_key": "TEST4854721587",
        "interval": "3min",
        "openTime": open_time,
        "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
        "volume": 1000.0, "open_interest": 50000.0,
    }
    c.update(over)
    return c


class TestDurableCount:
    def test_successful_commit_publishes_count_and_rows(self, db):
        stored = record_option_candles(db, [
            _candle("2024-10-31T09:15:00"),
            _candle("2024-10-31T09:18:00"),
        ])
        assert stored == 2
        assert count_option_candles(db, "TEST4854721587") == 2

    def test_outer_rollback_after_partial_failure_leaves_no_rows(self, db):
        """Rollback undoes the batch, including rows before the bad row."""
        real_commit = db.commit
        calls = {"n": 0}

        def _fail_first_commit():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("commit failed")
            return real_commit()

        db.commit = _fail_first_commit
        try:
            with pytest.raises(RuntimeError, match="commit failed"):
                record_option_candles(db, [
                    _candle("2024-10-31T09:15:00"),
                    _candle("2024-10-31T09:18:00"),
                ])
        finally:
            db.commit = real_commit
        db.rollback()
        assert count_option_candles(db, "TEST4854721587") == 0

    def test_bad_row_does_not_lose_good_rows(self, db):
        stored = record_option_candles(db, [
            _candle("2024-10-31T09:15:00"),
            _candle("2024-10-31T09:18:00", open="bad"),
            _candle("2024-10-31T09:21:00"),
        ])
        assert stored == 2
        assert count_option_candles(db, "TEST4854721587") == 2


    def test_open_savepoints_do_not_accumulate_across_batch(self, db):
        """Review 4854721587 follow-up: a large batch must not leave one
        open nested savepoint per row. After recording, no nested
        transaction may still be open (each row's savepoint was released;
        the batch commit then closes the outer transaction)."""
        candles = [_candle(f"2024-10-31T09:{m:02d}:00") for m in range(30)]
        stored = record_option_candles(db, candles)
        assert stored == 30
        assert not db.in_nested_transaction()
        assert count_option_candles(db, "TEST4854721587") == 30

    def test_large_batch_releases_savepoints_in_bounded_chunks(self, db):
        """Review 4854721587 lifecycle: open savepoints are released every
        _SAVEPOINT_CHUNK rows, so a huge batch cannot accumulate unbounded
        nested savepoints. The final-commit failure still propagates with
        no count published; earlier released chunks are durable (retry is
        an idempotent upsert), while a sub-chunk batch stays
        all-or-nothing (test_outer_rollback_after_partial_failure)."""
        real_commit = db.commit
        calls = {"n": 0}

        def _fail_first_commit():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("batch commit failed")
            return real_commit()

        db.commit = _fail_first_commit
        candles = [
            _candle(f"2024-10-31T{10 + (m // 60):02d}:{m % 60:02d}:00")
            for m in range(501)
        ]
        try:
            with pytest.raises(RuntimeError, match="batch commit failed"):
                record_option_candles(db, candles)
        finally:
            db.commit = real_commit
        db.rollback()
        # First chunk (500 released savepoints) is durable; the tail row
        # was in the unreleased final chunk and rolled back.
        assert count_option_candles(db, "TEST4854721587") == 500


# ---------------------------------------------------------------------------
# Review 4854721587 — PostgreSQL row-level recovery (disposable instance)
# ---------------------------------------------------------------------------

def _pg_option_candle_session():
    """Disposable PostgreSQL session, or None (skip) when unavailable.

    Uses the ``pgserver`` wheel installed at /tmp/pglib when present, else
    the STRIKENOVA_TEST_PG_URL environment variable. A CHECK constraint
    (open > 0) is added to the option_candle table so one row fails at the
    DATABASE level — the failure mode the parent implementation could not
    recover from (whole batch lost) and the validation-level bad-row test
    above cannot reproduce.
    """
    import os
    import sys

    url = os.environ.get("STRIKENOVA_TEST_PG_URL")
    if not url:
        for candidate in ("/tmp/pglib",):
            if candidate not in sys.path and os.path.isdir(candidate):
                sys.path.insert(0, candidate)
        try:
            import pgserver
        except Exception:
            return None
        server = pgserver.get_server("/tmp/pgtest-review1587")
        url = server.get_uri(database="postgres")
        # pgserver returns a psycopg2-style URI; SQLAlchemy needs the dialect.
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    try:
        from sqlalchemy import create_engine, event

        engine = create_engine(url)
        Base.metadata.create_all(engine)

        @event.listens_for(engine, "connect")
        def _fk(dbapi_connection, _record):
            pass

        from sqlalchemy import text as _text
        with engine.begin() as conn:
            exists = conn.execute(_text(
                "SELECT 1 FROM pg_constraint WHERE conname='ck_open_positive'"
            )).first()
            if not exists:
                conn.execute(_text(
                    "ALTER TABLE option_candles ADD CONSTRAINT ck_open_positive "
                    "CHECK (open > 0)"
                ))
        return sessionmaker(bind=engine)(), engine
    except Exception:
        return None


def test_postgresql_row_level_recovery_after_database_failure():
    """Real PostgreSQL: a CHECK-violating row must not poison the batch.

    Good row, DB-rejected row, good row -> stored == 2, exactly the two
    good rows persisted. This is the recovery the savepoint exists for;
    the parent implementation lost the whole batch here (stored=0).
    """
    provisioned = _pg_option_candle_session()
    if provisioned is None:
        pytest.skip(
            "disposable PostgreSQL unavailable "
            "(install pgserver wheel or set STRIKENOVA_TEST_PG_URL)"
        )
    db, engine = provisioned
    try:
        from sqlalchemy import text
        # Clean slate for reruns.
        db.execute(text("DELETE FROM option_candles WHERE instrument_key='TESTPG1587'"))
        db.commit()

        def candle(open_time, price):
            return {
                "instrument_key": "TESTPG1587", "interval": "3min",
                "openTime": open_time, "open": price, "high": price,
                "low": price, "close": price, "volume": 1.0,
                "open_interest": 0.0,
            }

        stored = record_option_candles(db, [
            candle("2024-10-31T09:15:00", 10.0),
            candle("2024-10-31T09:18:00", -5.0),  # violates CHECK (open > 0)
            candle("2024-10-31T09:21:00", 11.0),
        ])
        assert stored == 2, stored
        assert count_option_candles(db, "TESTPG1587") == 2
        db.rollback()
        # Durable: still there after the batch transaction has ended.
        assert count_option_candles(db, "TESTPG1587") == 2
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# Review 4853428045 — lease acquire must not read a stale RR snapshot
# ---------------------------------------------------------------------------

def _pg_lease_engine():
    """Disposable PostgreSQL with lease schema installed, or None (skip)."""
    import os
    import sys

    url = os.environ.get("STRIKENOVA_TEST_PG_URL")
    if not url:
        for candidate in ("/tmp/pglib",):
            if candidate not in sys.path and os.path.isdir(candidate):
                sys.path.insert(0, candidate)
        try:
            import pgserver
        except Exception:
            return None
        server = pgserver.get_server("/tmp/pgtest-review8045")
        url = server.get_uri(database="postgres").replace(
            "postgresql://", "postgresql+psycopg://", 1
        )
    try:
        from sqlalchemy import create_engine
        from sqlalchemy.pool import NullPool

        import app._migration_lease as lease

        engine = create_engine(url, poolclass=NullPool)

        def run(sql):
            with engine.begin() as c:
                c.execute(text(sql))

        # Idempotent-ish install for reruns on a warm disposable instance.
        from sqlalchemy import text

        try:
            run(lease.CREATE_SCHEMA_SQL)
        except Exception:
            pass
        try:
            for s in lease.CREATE_TABLES_SQL:
                run(s)
        except Exception:
            pass
        # Idempotent function reinstall: DROP ... CASCADE-free overwrite on
        # warm instances (CREATE FUNCTION fails if the signature exists).
        for stmt in lease.FUNCTION_SQL:
            try:
                run(stmt)
            except Exception:
                head = stmt.strip().split("(")[0]
                name = head.rsplit(" ", 1)[-1].strip()
                run(f"DROP FUNCTION IF EXISTS {name}(integer, text, double precision, integer)")
                run(f"DROP FUNCTION IF EXISTS {name}(integer, text)")
                run(f"DROP FUNCTION IF EXISTS {name}()")
                run(stmt)
        return engine
    except Exception:
        return None  # disposable PostgreSQL unreachable/unprovisionable: SKIP


def test_lease_acquire_rejects_stale_repeatable_read_snapshot():
    """4853428045: a REPEATABLE READ transaction that took its snapshot
    before the barrier closed must not acquire the lease from the stale
    'open' barrier. With the control-row FOR UPDATE lock the read either
    serializes (40001) or sees 'closed' and refuses — never admits."""
    engine = _pg_lease_engine()
    if engine is None:
        pytest.skip("disposable PostgreSQL unavailable")
    from sqlalchemy import text

    token = "t" * 40

    def seed(barrier):
        with engine.begin() as c:
            c.execute(text("DELETE FROM migration_internal.migration_lease"))
            c.execute(text("DELETE FROM migration_internal.lease_protocol"))
            c.execute(
                text(
                    "INSERT INTO migration_internal.lease_protocol "
                    "VALUES (true,1,1,1,:b,'ready',now(),'probe','')"
                ),
                {"b": barrier},
            )
            c.execute(
                text(
                    "INSERT INTO migration_internal.migration_lease "
                    "(lease_name,protocol_version,generation) "
                    "VALUES ('migration-lease',1,0)"
                )
            )

    try:
        # Control: open barrier admits (proves the harness itself works).
        seed("open")
        with engine.begin() as c:
            row = c.execute(
                text(
                    "SELECT out_generation FROM "
                    "migration_internal.lease_acquire_v1(1,:t,60,5000)"
                ),
                {"t": token},
            ).all()
            assert row and row[0][0] == 1

        # Race: RR snapshot taken while open, barrier closes+commits,
        # then acquire runs inside the stale snapshot transaction.
        seed("open")
        stale = engine.connect()
        stale.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        stale.execute(
            text("SELECT barrier_state FROM migration_internal.lease_protocol WHERE singleton")
        ).scalar()
        with engine.begin() as c:
            c.execute(
                text(
                    "UPDATE migration_internal.lease_protocol "
                    "SET barrier_state='closed' WHERE singleton"
                )
            )
        try:
            admitted = stale.execute(
                text(
                    "SELECT out_generation FROM "
                    "migration_internal.lease_acquire_v1(1,:t,60,5000)"
                ),
                {"t": token},
            ).all()
        except Exception:
            admitted = None  # serialization failure or closed-barrier refusal
        finally:
            try:
                stale.rollback()
            except Exception:
                pass
            stale.close()
        assert admitted is None, (
            "stale REPEATABLE READ snapshot acquired the lease after the "
            "barrier closed (review 4853428045)"
        )
    finally:
        engine.dispose()
