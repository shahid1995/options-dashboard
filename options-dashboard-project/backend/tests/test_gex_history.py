"""Tests for the Phase 7.3 GEX-snapshot persistence repository."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.services import gex_history


TEST_OWNER = "test-owner"


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = TestSession()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


def _snap(**overrides):
    """One valid GEX snapshot with sensible defaults."""
    base = {
        "symbol": "NIFTY",
        "expiry": "2026-08-28",
        "spot": 25512.0,
        "methodology": "GEX_STANDARD_V1",
        "signConvention": "NAIVE_DEALER_CONVENTION",
        "callGex": 125000000.0,
        "putGex": -98000000.0,
        "netGex": 27000000.0,
        "availabilityStatus": "available",
        "validStrikeCount": 20,
        "totalStrikeCount": 20,
        "chainAgeMs": 1200.0,
        "capturedAt": "2026-08-22T09:00:00+00:00",
        "strikeData": [
            {
                "strike": 25500,
                "callGamma": 0.0025,
                "callOi": 5000,
                "callIv": 0.1824,
                "callGex": 79687500.0,
                "putGamma": 0.0022,
                "putOi": 4500,
                "putIv": 0.1910,
                "putGex": -56430937.5,
                "netGex": 23256562.5,
                "status": "available",
            }
        ],
        "expiryData": [
            {
                "expiry": "2026-08-28",
                "callGex": 125000000.0,
                "putGex": -98000000.0,
                "netGex": 27000000.0,
                "availabilityStatus": "available",
                "validStrikeCount": 20,
                "totalStrikeCount": 20,
            }
        ],
        "methodologyMetadata": {
            "gexVersion": "GEX_STANDARD_V1",
            "formula": "gamma * oi * spot^2 * 0.01",
            "oiUnit": "contracts",
        },
    }
    base.update(overrides)
    return base


# ---- Record + query roundtrip ------------------------------------------------


def test_record_and_query_roundtrip(db_session):
    assert gex_history.record_gex_snapshot(db_session, _snap(), owner_id=TEST_OWNER) == 1
    rows = gex_history.get_gex_snapshots(db_session, "NIFTY", owner_id=TEST_OWNER)
    assert len(rows) == 1
    assert rows[0]["symbol"] == "NIFTY"
    assert rows[0]["owner_id"] == TEST_OWNER
    assert rows[0]["spot"] == 25512.0
    assert rows[0]["callGex"] == 125000000.0
    assert rows[0]["putGex"] == -98000000.0
    assert rows[0]["netGex"] == 27000000.0
    assert rows[0]["availabilityStatus"] == "available"
    assert rows[0]["expiry"] == "2026-08-28"
    assert len(rows[0]["strikeData"]) == 1
    assert rows[0]["strikeData"][0]["strike"] == 25500
    assert rows[0]["strikeData"][0]["callGamma"] == 0.0025
    assert rows[0]["strikeData"][0]["callOi"] == 5000
    assert rows[0]["strikeData"][0]["callIv"] == 0.1824
    assert len(rows[0]["expiryData"]) == 1
    assert rows[0]["methodologyMetadata"]["formula"] == "gamma * oi * spot^2 * 0.01"
    assert rows[0]["methodologyMetadata"]["oiUnit"] == "contracts"


# ---- Query filters -----------------------------------------------------------


def test_query_filters_by_expiry(db_session):
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt="2026-08-22T09:00:00+00:00"), owner_id=TEST_OWNER)
    gex_history.record_gex_snapshot(
        db_session, _snap(expiry="2026-09-04", capturedAt="2026-08-22T09:05:00+00:00"), owner_id=TEST_OWNER
    )
    assert len(gex_history.get_gex_snapshots(db_session, "NIFTY", owner_id=TEST_OWNER)) == 2
    near = gex_history.get_gex_snapshots(db_session, "NIFTY", expiry="2026-08-28", owner_id=TEST_OWNER)
    assert len(near) == 1 and near[0]["expiry"] == "2026-08-28"


def test_query_returns_oldest_first(db_session):
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt="2026-08-22T09:10:00+00:00"), owner_id=TEST_OWNER)
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt="2026-08-22T09:00:00+00:00"), owner_id=TEST_OWNER)
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt="2026-08-22T09:05:00+00:00"), owner_id=TEST_OWNER)
    rows = gex_history.get_gex_snapshots(db_session, "NIFTY", owner_id=TEST_OWNER)
    times = [r["capturedAt"] for r in rows]
    assert times == sorted(times)


def test_query_since_filter(db_session):
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt="2026-08-22T09:00:00+00:00"), owner_id=TEST_OWNER)
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt="2026-08-22T09:10:00+00:00"), owner_id=TEST_OWNER)
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt="2026-08-22T09:20:00+00:00"), owner_id=TEST_OWNER)
    since = datetime.fromisoformat("2026-08-22T09:05:00+00:00")
    rows = gex_history.get_gex_snapshots(db_session, "NIFTY", since=since, owner_id=TEST_OWNER)
    assert len(rows) == 2
    # SQLite strips timezone; compare as naive datetimes
    naive_since = since.replace(tzinfo=None)
    assert all(
        datetime.fromisoformat(r["capturedAt"]).replace(tzinfo=None) >= naive_since
        for r in rows
    )


def test_query_limit(db_session):
    for i in range(5):
        gex_history.record_gex_snapshot(
            db_session, _snap(capturedAt=f"2026-08-22T09:0{i}:00+00:00"), owner_id=TEST_OWNER
        )
    rows = gex_history.get_gex_snapshots(db_session, "NIFTY", limit=3, owner_id=TEST_OWNER)
    assert len(rows) == 3


def test_query_limit_returns_newest_window_oldest_first(db_session):
    """limit=500 over >500 rows must keep the newest 500, not the oldest."""
    base = datetime(2026, 8, 22, 9, 0, tzinfo=timezone.utc)
    for i in range(520):
        captured = (base + timedelta(seconds=i)).isoformat()
        assert gex_history.record_gex_snapshot(
            db_session, _snap(capturedAt=captured, netGex=float(i)), owner_id=TEST_OWNER
        ) == 1

    rows = gex_history.get_gex_snapshots(db_session, "NIFTY", limit=500, owner_id=TEST_OWNER)
    assert len(rows) == 500
    assert rows[0]["netGex"] == 20.0
    assert rows[-1]["netGex"] == 519.0
    times = [r["capturedAt"] for r in rows]
    assert times == sorted(times)

    latest = gex_history.get_latest_snapshot(db_session, "NIFTY", owner_id=TEST_OWNER)
    assert latest is not None
    assert latest["netGex"] == 519.0

    # limit=1 returns the latest match, not the oldest.
    newest_one = gex_history.get_gex_snapshots(db_session, "NIFTY", limit=1, owner_id=TEST_OWNER)
    assert len(newest_one) == 1
    assert newest_one[0]["netGex"] == 519.0


def test_latest_and_limit_prefer_newest_id_on_timestamp_tie(db_session):
    same_time = "2026-08-22T09:00:00+00:00"
    assert gex_history.record_gex_snapshot(
        db_session, _snap(capturedAt=same_time, netGex=1.0), owner_id=TEST_OWNER
    ) == 1
    assert gex_history.record_gex_snapshot(
        db_session, _snap(capturedAt=same_time, netGex=2.0), owner_id=TEST_OWNER
    ) == 1

    latest = gex_history.get_latest_snapshot(db_session, "NIFTY", owner_id=TEST_OWNER)
    assert latest is not None and latest["netGex"] == 2.0
    newest_one = gex_history.get_gex_snapshots(db_session, "NIFTY", limit=1, owner_id=TEST_OWNER)
    assert len(newest_one) == 1 and newest_one[0]["netGex"] == 2.0


# ---- Invalid inputs are skipped ---------------------------------------------


def test_invalid_spot_skipped(db_session):
    n = gex_history.record_gex_snapshot(db_session, _snap(spot=0), owner_id=TEST_OWNER)
    assert n == 0
    n = gex_history.record_gex_snapshot(db_session, _snap(spot=-100), owner_id=TEST_OWNER)
    assert n == 0
    n = gex_history.record_gex_snapshot(db_session, _snap(spot=None), owner_id=TEST_OWNER)
    assert n == 0


def test_invalid_status_skipped(db_session):
    n = gex_history.record_gex_snapshot(db_session, _snap(availabilityStatus="bogus"), owner_id=TEST_OWNER)
    assert n == 0
    assert gex_history.count_gex_snapshots(db_session, "NIFTY", owner_id=TEST_OWNER) == 0


def test_missing_symbol_skipped(db_session):
    n = gex_history.record_gex_snapshot(db_session, _snap(symbol=""), owner_id=TEST_OWNER)
    assert n == 0


def test_missing_expiry_skipped(db_session):
    n = gex_history.record_gex_snapshot(db_session, _snap(expiry=None), owner_id=TEST_OWNER)
    assert n == 0


def test_empty_input_records_nothing(db_session):
    assert gex_history.record_gex_snapshot(db_session, {}, owner_id=TEST_OWNER) == 0
    assert gex_history.record_gex_snapshot(db_session, None, owner_id=TEST_OWNER) == 0
    assert gex_history.count_gex_snapshots(db_session, "NIFTY", owner_id=TEST_OWNER) == 0


def test_null_gex_values_are_stored_as_null(db_session):
    gex_history.record_gex_snapshot(
        db_session,
        _snap(callGex=None, putGex=None, netGex=None, availabilityStatus="unavailable"), owner_id=TEST_OWNER
    )
    rows = gex_history.get_gex_snapshots(db_session, "NIFTY", owner_id=TEST_OWNER)
    assert len(rows) == 1
    assert rows[0]["callGex"] is None
    assert rows[0]["putGex"] is None
    assert rows[0]["netGex"] is None


# ---- Prune -------------------------------------------------------------------


def test_prune_removes_old_snapshots_only(db_session):
    now = datetime.now(timezone.utc)
    gex_history.record_gex_snapshot(
        db_session, _snap(capturedAt=(now - timedelta(days=200)).isoformat()), owner_id=TEST_OWNER
    )
    gex_history.record_gex_snapshot(
        db_session, _snap(capturedAt=(now - timedelta(days=10)).isoformat()), owner_id=TEST_OWNER
    )
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt=now.isoformat()), owner_id=TEST_OWNER)
    assert gex_history.prune_gex_snapshots(
        db_session, retention_days=90, owner_id=TEST_OWNER,
    ) == 1
    rows = gex_history.get_gex_snapshots(db_session, "NIFTY", owner_id=TEST_OWNER)
    assert len(rows) == 2


@pytest.mark.parametrize("owner", [None, "", "   "])
def test_ownerless_prune_is_rejected_before_db_access(owner):
    db = MagicMock()

    with pytest.raises(ValueError, match="owner_id is required"):
        gex_history.prune_gex_snapshots(db, retention_days=90, owner_id=owner)

    assert db.mock_calls == []


def test_prune_owner_argument_is_required():
    db = MagicMock()

    with pytest.raises(TypeError):
        gex_history.prune_gex_snapshots(db, retention_days=90)

    assert db.mock_calls == []


def test_prune_only_deletes_expired_rows_for_explicit_owner(db_session):
    from app.models import GexSnapshot

    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=200)).isoformat()
    recent = (now - timedelta(days=10)).isoformat()

    assert gex_history.record_gex_snapshot(
        db_session, _snap(capturedAt=old, netGex=1.0), owner_id="owner-a",
    ) == 1
    assert gex_history.record_gex_snapshot(
        db_session, _snap(capturedAt=recent, netGex=2.0), owner_id="owner-a",
    ) == 1
    assert gex_history.record_gex_snapshot(
        db_session, _snap(capturedAt=old, netGex=3.0), owner_id="owner-b",
    ) == 1
    assert gex_history.record_gex_snapshot(
        db_session, _snap(capturedAt=recent, netGex=4.0), owner_id="owner-b",
    ) == 1
    # Legacy ownerless row older than the cutoff must remain untouched.
    db_session.add(
        GexSnapshot(
            owner_id=None,
            symbol="NIFTY",
            expiry="2026-08-28",
            spot=25512.0,
            methodology="GEX_STANDARD_V1",
            sign_convention="NAIVE_DEALER_CONVENTION",
            availability_status="available",
            valid_strike_count=0,
            total_strike_count=0,
            captured_at=now - timedelta(days=200),
            net_gex=5.0,
            strike_data="[]",
            expiry_data="[]",
            methodology_metadata="{}",
        )
    )
    db_session.commit()

    assert gex_history.prune_gex_snapshots(
        db_session, retention_days=90, owner_id="owner-a",
    ) == 1

    remaining = db_session.query(GexSnapshot).all()
    assert sorted(row.net_gex for row in remaining) == [2.0, 3.0, 4.0, 5.0]
    assert {
        owner: sum(1 for row in remaining if row.owner_id == owner)
        for owner in ("owner-a", "owner-b", None)
    } == {"owner-a": 1, "owner-b": 2, None: 1}

    # Owner B's cleanup still cannot delete the ownerless legacy row.
    db_session.expire_all()
    assert gex_history.prune_gex_snapshots(
        db_session, retention_days=90, owner_id="owner-b",
    ) == 1
    remaining = db_session.query(GexSnapshot).all()
    assert sorted(row.net_gex for row in remaining) == [2.0, 4.0, 5.0]
    assert [
        row.owner_id for row in remaining if row.owner_id is None
    ] == [None]
    assert db_session.query(GexSnapshot).filter(
        GexSnapshot.owner_id.is_(None),
    ).one().net_gex == 5.0


# ---- Count -------------------------------------------------------------------


def test_count_gex_snapshots(db_session):
    assert gex_history.count_gex_snapshots(db_session, "NIFTY", owner_id=TEST_OWNER) == 0
    gex_history.record_gex_snapshot(db_session, _snap(), owner_id=TEST_OWNER)
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt="2026-08-22T09:05:00+00:00"), owner_id=TEST_OWNER)
    assert gex_history.count_gex_snapshots(db_session, "NIFTY", owner_id=TEST_OWNER) == 2
    assert gex_history.count_gex_snapshots(db_session, "BANKNIFTY", owner_id=TEST_OWNER) == 0


# ---- Latest snapshot ---------------------------------------------------------


def test_latest_snapshot(db_session):
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt="2026-08-22T09:00:00+00:00"), owner_id=TEST_OWNER)
    gex_history.record_gex_snapshot(db_session, _snap(capturedAt="2026-08-22T09:10:00+00:00"), owner_id=TEST_OWNER)
    latest = gex_history.get_latest_snapshot(db_session, "NIFTY", owner_id=TEST_OWNER)
    assert latest is not None
    # SQLite stores naive datetimes (no timezone offset)
    assert latest["capturedAt"].startswith("2026-08-22T09:10:00")


def test_latest_snapshot_empty(db_session):
    assert gex_history.get_latest_snapshot(db_session, "NIFTY", owner_id=TEST_OWNER) is None


# ---- Multi-symbol isolation --------------------------------------------------


def test_multi_symbol_isolation(db_session):
    gex_history.record_gex_snapshot(db_session, _snap(symbol="NIFTY"), owner_id=TEST_OWNER)
    gex_history.record_gex_snapshot(db_session, _snap(symbol="BANKNIFTY"), owner_id=TEST_OWNER)
    assert len(gex_history.get_gex_snapshots(db_session, "NIFTY", owner_id=TEST_OWNER)) == 1
    assert len(gex_history.get_gex_snapshots(db_session, "BANKNIFTY", owner_id=TEST_OWNER)) == 1


# ---- Explicit owner contract -------------------------------------------------


@pytest.mark.parametrize("owner", [None, "", "   "])
def test_ownerless_writes_and_reads_are_rejected_before_db_access(owner):
    db = MagicMock()

    with pytest.raises(ValueError, match="owner_id is required"):
        gex_history.record_gex_snapshot(db, _snap(), owner_id=owner)
    with pytest.raises(ValueError, match="owner_id is required"):
        gex_history.record_gex_snapshot(
            db, _snap(), owner_id=owner, data_source="api_upload",
        )
    with pytest.raises(ValueError, match="owner_id is required"):
        gex_history.record_gex_snapshot(
            db, _snap(), owner_id=owner,
            connection_id="conn-1", data_source="analytics_token",
        )
    with pytest.raises(ValueError, match="owner_id is required"):
        gex_history.get_gex_snapshots(db, "NIFTY", owner_id=owner)
    with pytest.raises(ValueError, match="owner_id is required"):
        gex_history.get_latest_snapshot(db, "NIFTY", owner_id=owner)
    with pytest.raises(ValueError, match="owner_id is required"):
        gex_history.count_gex_snapshots(db, "NIFTY", owner_id=owner)

    assert db.mock_calls == []


def test_owner_argument_is_required_on_all_history_operations():
    db = MagicMock()

    with pytest.raises(TypeError):
        gex_history.record_gex_snapshot(db, _snap())
    with pytest.raises(TypeError):
        gex_history.get_gex_snapshots(db, "NIFTY")
    with pytest.raises(TypeError):
        gex_history.get_latest_snapshot(db, "NIFTY")
    with pytest.raises(TypeError):
        gex_history.count_gex_snapshots(db, "NIFTY")

    assert db.mock_calls == []


def test_owner_reads_and_counts_are_isolated(db_session):
    assert gex_history.record_gex_snapshot(
        db_session,
        _snap(capturedAt="2026-08-22T09:00:00+00:00", netGex=11.0),
        owner_id="owner-a",
    ) == 1
    assert gex_history.record_gex_snapshot(
        db_session,
        _snap(capturedAt="2026-08-22T09:10:00+00:00", netGex=22.0),
        owner_id="owner-b",
    ) == 1

    rows_a = gex_history.get_gex_snapshots(db_session, "NIFTY", owner_id="owner-a")
    rows_b = gex_history.get_gex_snapshots(db_session, "NIFTY", owner_id="owner-b")
    assert len(rows_a) == 1
    assert len(rows_b) == 1
    assert rows_a[0]["owner_id"] == "owner-a"
    assert rows_a[0]["netGex"] == 11.0
    assert rows_b[0]["owner_id"] == "owner-b"
    assert rows_b[0]["netGex"] == 22.0

    latest_a = gex_history.get_latest_snapshot(db_session, "NIFTY", owner_id="owner-a")
    latest_b = gex_history.get_latest_snapshot(db_session, "NIFTY", owner_id="owner-b")
    assert latest_a is not None and latest_a["owner_id"] == "owner-a"
    assert latest_a["netGex"] == 11.0
    assert latest_b is not None and latest_b["owner_id"] == "owner-b"
    assert latest_b["netGex"] == 22.0

    assert gex_history.count_gex_snapshots(db_session, owner_id="owner-a") == 1
    assert gex_history.count_gex_snapshots(db_session, owner_id="owner-b") == 1
    assert gex_history.count_gex_snapshots(
        db_session, "NIFTY", owner_id="owner-a",
    ) == 1
    assert gex_history.count_gex_snapshots(
        db_session, "BANKNIFTY", owner_id="owner-a",
    ) == 0


def test_valid_owner_write_without_provenance_stores_owner(db_session):
    assert gex_history.record_gex_snapshot(
        db_session, _snap(), owner_id="owner-valid",
    ) == 1
    rows = gex_history.get_gex_snapshots(db_session, "NIFTY", owner_id="owner-valid")
    assert len(rows) == 1
    assert rows[0]["owner_id"] == "owner-valid"
    assert rows[0]["data_source"] is None
    assert rows[0]["connection_id"] is None
