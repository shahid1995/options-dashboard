"""Regression coverage for the bounded latest-window GEX regime endpoint."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import app.routers.historical_gex as historical_gex
from app.services.historical_gex_analytics import GexAnalyticsEngine


def _make_regime_engine(
    timestamps, database, net_gex_values=None, unavailable_timestamps=frozenset()
):
    aggregated = []
    regime_calls = []
    values = net_gex_values or [100.0 if ts.minute % 2 == 0 else -100.0 for ts in timestamps]
    net_gex_by_timestamp = dict(zip(timestamps, values))

    class FakeAnalyticsEngine:
        def __init__(self, db):
            assert db is database

        def get_timestamps(self, start, end):
            return timestamps

        def aggregate_timestamps_bulk(self, selected_timestamps):
            aggregated.extend(selected_timestamps)
            result = []
            for ts in selected_timestamps:
                if ts in unavailable_timestamps:
                    continue
                result.append(
                    SimpleNamespace(
                        timestamp=ts,
                        spot=25000.0,
                        net_gex=net_gex_by_timestamp[ts],
                    )
                )
            return result

        def compute_regime_series(self, aggregates):
            regimes = []
            previous = None
            start_idx = 0
            for i, agg in enumerate(aggregates):
                regime = "POSITIVE_GAMMA" if agg.net_gex > 0 else "NEGATIVE_GAMMA"
                transition = None
                if previous is not None and previous != regime:
                    transition = f"{previous}→{regime}"
                    start_idx = i
                regimes.append(
                    SimpleNamespace(
                        timestamp=agg.timestamp,
                        spot=agg.spot,
                        net_gex=agg.net_gex,
                        regime=regime,
                        previous_regime=previous,
                        regime_transition=transition,
                        regime_duration=i - start_idx + 1,
                    )
                )
                previous = regime
            regime_calls.append(regimes)
            return regimes

    return FakeAnalyticsEngine, aggregated, regime_calls


def test_get_regime_reports_lookback_continuity_and_window_transition(monkeypatch):
    timestamps = [datetime(2026, 12, 29, 9, 15) + timedelta(minutes=3 * i) for i in range(4)]
    # Look-back [0, 1] and the first selected observation [2] share POSITIVE_GAMMA;
    # [3] is the transition inside the returned window.
    net_gex_values = [100.0, 100.0, 100.0, -100.0]
    database = object()
    engine, aggregated, _ = _make_regime_engine(timestamps, database, net_gex_values)
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", engine)

    response = historical_gex.get_regime(
        start=None,
        end=None,
        limit=2,
        _user=object(),
        db=database,
    )

    # The bounded look-back must be aggregated before regime classification.
    assert aggregated == timestamps
    assert response.count == 2
    window_timestamps = [ts.isoformat() for ts in timestamps[-2:]]
    assert [regime.timestamp for regime in response.regimes] == window_timestamps

    first, second = response.regimes
    # First returned observation continues the pre-window regime: its duration
    # includes both look-back observations rather than restarting at 1.
    assert first.timestamp == timestamps[2].isoformat()
    assert first.regime == "POSITIVE_GAMMA"
    assert first.previousRegime == "POSITIVE_GAMMA"
    assert first.regimeTransition is None
    assert first.regimeDuration == 3

    # The transition is correctly represented in the serialized response.
    assert second.timestamp == timestamps[3].isoformat()
    assert second.regime == "NEGATIVE_GAMMA"
    assert second.previousRegime == "POSITIVE_GAMMA"
    assert second.regimeTransition == "POSITIVE_GAMMA→NEGATIVE_GAMMA"
    assert second.regimeDuration == 1

    # Look-back observations stay internal and are not returned externally.
    assert timestamps[0].isoformat() not in window_timestamps
    assert timestamps[1].isoformat() not in window_timestamps


def test_get_regime_aggregates_bounded_lookback_but_returns_only_selected_window(monkeypatch):
    timestamps = [datetime(2026, 12, 29, 9, 15) + timedelta(minutes=3 * i) for i in range(5)]
    database = object()
    engine, aggregated, _ = _make_regime_engine(timestamps, database)
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", engine)

    response = historical_gex.get_regime(
        start=None,
        end=None,
        limit=2,
        _user=object(),
        db=database,
    )

    # The newest window is [3, 4]. Up to `limit` immediately prior
    # observations [1, 2] are supplied so the leading regime duration is
    # computed from the bounded look-back rather than starting at the window.
    assert aggregated[:4] == timestamps[1:5]
    assert aggregated[:4] == timestamps[-2 - 2:]
    assert aggregated[:4] == sorted(aggregated[:4])
    assert response.count == len(timestamps[-2:])
    assert [regime.timestamp for regime in response.regimes] == [
        ts.isoformat() for ts in timestamps[-2:]
    ]
    # Look-back observations must not leak into the outward response.
    assert timestamps[1].isoformat() not in [regime.timestamp for regime in response.regimes]
    assert timestamps[2].isoformat() not in [regime.timestamp for regime in response.regimes]


def test_get_regime_handles_insufficient_prior_observations(monkeypatch):
    timestamps = [datetime(2026, 12, 29, 9, 15) + timedelta(minutes=3 * i) for i in range(4)]
    database = object()
    engine, aggregated, _ = _make_regime_engine(timestamps, database)
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", engine)

    response = historical_gex.get_regime(
        start=None,
        end=None,
        limit=3,
        _user=object(),
        db=database,
    )

    # Only one prior observation exists; the calculation stays bounded.
    assert aggregated == timestamps[0:4]
    assert response.count == 3
    assert [regime.timestamp for regime in response.regimes] == [
        ts.isoformat() for ts in timestamps[-3:]
    ]


def test_get_regime_returns_empty_without_observations(monkeypatch):
    timestamps = []
    database = object()
    engine, aggregated, _ = _make_regime_engine(timestamps, database)
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", engine)

    response = historical_gex.get_regime(
        start=None,
        end=None,
        limit=2,
        _user=object(),
        db=database,
    )

    assert aggregated == []
    assert response.count == 0
    assert response.regimes == []

def test_get_history_uses_latest_limit_but_preserves_chronological_order(monkeypatch):
    timestamps = [datetime(2026, 12, 29, 9, 15) + timedelta(minutes=3 * i) for i in range(5)]
    selected = []

    class FakeAnalyticsEngine(GexAnalyticsEngine):
        def __init__(self, db):
            assert db is database

        def get_timestamps(self, start, end):
            return timestamps

        def get_previous_timestamps(self, before, limit=2):
            prior = [ts for ts in timestamps if ts < before]
            return prior[-limit:]

        def aggregate_timestamps_bulk(self, selected_timestamps):
            selected.extend(selected_timestamps)
            return [
                SimpleNamespace(
                    timestamp=ts,
                    spot=25000.0,
                    call_gex=100.0 * (timestamps.index(ts) + 1),
                    put_gex=0.0,
                    net_gex=100.0 * (timestamps.index(ts) + 1),
                    absolute_gex=abs(100.0 * (timestamps.index(ts) + 1)),
                    instrument_count=1,
                    strike_count=1,
                )
                for ts in selected_timestamps
            ]

    database = object()
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", FakeAnalyticsEngine)

    response = historical_gex.get_history(
        start=None,
        end=None,
        limit=2,
        _user=object(),
        db=database,
    )

    assert selected == timestamps[-4:]
    assert selected == sorted(selected)
    assert response.count == 2
    # The first returned row uses the two preceding observations as context.
    assert response.changes[0].previousNetGex == 300.0
    assert response.changes[0].gexChange == 100.0
    assert response.accelerations[0].acceleration == 0.0
    assert response.changes[1].previousNetGex == 400.0
    assert response.changes[1].gexChange == 100.0
    assert response.accelerations[1].acceleration == 0.0


def test_get_history_calculates_true_beginning_without_context(monkeypatch):
    timestamps = [
        datetime(2026, 12, 29, 9, 15),
        datetime(2026, 12, 29, 9, 18),
    ]
    selected = []

    class FakeAnalyticsEngine(GexAnalyticsEngine):
        def __init__(self, db):
            assert db is database

        def get_timestamps(self, start, end):
            return timestamps

        def get_previous_timestamps(self, before, limit=2):
            prior = [ts for ts in timestamps if ts < before]
            return prior[-limit:]

        def aggregate_timestamps_bulk(self, selected_timestamps):
            selected.extend(selected_timestamps)
            return [
                SimpleNamespace(
                    timestamp=ts,
                    spot=25000.0,
                    call_gex=100.0 * (i + 1),

                    put_gex=0.0,
                    net_gex=100.0 * (i + 1),
                    absolute_gex=abs(100.0 * (i + 1)),
                    instrument_count=1,
                    strike_count=1,
                )
                for i, ts in enumerate(selected_timestamps)
            ]
    database = object()
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", FakeAnalyticsEngine)

    response = historical_gex.get_history(
        start=None,
        end=None,
        limit=2,
        _user=object(),
        db=database,
    )

    assert selected == timestamps
    assert response.count == 2
    # The first observation has no preceding context.
    assert response.changes[0].previousNetGex is None
    assert response.changes[0].gexChange is None
    assert response.accelerations[0].acceleration is None
    # The second observation has one preceding observation, enough for change
    # but not for acceleration.
    assert response.changes[1].previousNetGex == 100.0
    assert response.changes[1].gexChange == 100.0
    assert response.accelerations[1].acceleration is None


def test_get_regime_marks_lower_bound_when_sentinel_matches(monkeypatch):
    timestamps = [datetime(2026, 12, 29, 9, 15) + timedelta(minutes=3 * i) for i in range(5)]
    values = [-100.0, -100.0, -100.0, -100.0, 100.0]
    database = object()
    engine, _, _ = _make_regime_engine(timestamps, database, values)
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", engine)

    response = historical_gex.get_regime(
        start=None, end=None, limit=2, _user=object(), db=database
    )

    assert response.regimes[0].regime == "NEGATIVE_GAMMA"
    assert response.regimes[0].regimeDurationIsLowerBound is True
    assert response.regimes[1].regime == "NEGATIVE_GAMMA" or response.regimes[1].regime == "POSITIVE_GAMMA"
    assert response.regimes[1].regimeDurationIsLowerBound is False


def test_get_regime_marks_exact_when_sentinel_differs(monkeypatch):
    timestamps = [datetime(2026, 12, 29, 9, 15) + timedelta(minutes=3 * i) for i in range(5)]
    values = [100.0, -100.0, -100.0, -100.0, 100.0]
    database = object()
    engine, _, _ = _make_regime_engine(timestamps, database, values)
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", engine)

    response = historical_gex.get_regime(
        start=None, end=None, limit=2, _user=object(), db=database
    )

    assert response.regimes[0].regime == "NEGATIVE_GAMMA"
    assert response.regimes[0].regimeDurationIsLowerBound is False


def test_get_regime_marks_unknown_when_sentinel_aggregate_unavailable(monkeypatch):
    timestamps = [datetime(2026, 12, 29, 9, 15) + timedelta(minutes=3 * i) for i in range(5)]
    values = [-100.0, -100.0, -100.0, -100.0, 100.0]
    database = object()
    engine, _, _ = _make_regime_engine(
        timestamps, database, values, unavailable_timestamps={timestamps[0]}
    )
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", engine)

    response = historical_gex.get_regime(
        start=None, end=None, limit=2, _user=object(), db=database
    )

    assert response.regimes[0].regime == "NEGATIVE_GAMMA"
    assert response.regimes[0].regimeDurationIsLowerBound is None


def test_get_regime_marks_unknown_when_sentinel_classification_unavailable(monkeypatch):
    timestamps = [datetime(2026, 12, 29, 9, 15) + timedelta(minutes=3 * i) for i in range(5)]
    values = [-100.0, -100.0, -100.0, -100.0, 100.0]
    net_gex_by_timestamp = dict(zip(timestamps, values))
    aggregated = []
    regime_calls = []

    class FakeAnalyticsEngine:
        def __init__(self, db):
            assert db is database

        def get_timestamps(self, start, end):
            return timestamps

        def aggregate_timestamps_bulk(self, selected_timestamps):
            aggregated.extend(selected_timestamps)
            return [
                SimpleNamespace(
                    timestamp=ts,
                    spot=25000.0,
                    net_gex=net_gex_by_timestamp[ts],
                )
                for ts in selected_timestamps
            ]

        def compute_regime_series(self, aggregates):
            regime_calls.append(list(aggregates))
            if len(aggregates) == 1:
                return []
            regimes = []
            previous = None
            start_idx = 0
            for i, agg in enumerate(aggregates):
                regime = "POSITIVE_GAMMA" if agg.net_gex > 0 else "NEGATIVE_GAMMA"
                transition = None
                if previous is not None and previous != regime:
                    transition = f"{previous}->{regime}"
                    start_idx = i
                regimes.append(
                    SimpleNamespace(
                        timestamp=agg.timestamp,
                        spot=agg.spot,
                        net_gex=agg.net_gex,
                        regime=regime,
                        previous_regime=previous,
                        regime_transition=transition,
                        regime_duration=i - start_idx + 1,
                    )
                )
                previous = regime
            return regimes

    database = object()
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", FakeAnalyticsEngine)

    response = historical_gex.get_regime(
        start=None, end=None, limit=2, _user=object(), db=database
    )

    assert response.regimes[0].regime == "NEGATIVE_GAMMA"
    assert response.regimes[0].regimeDurationIsLowerBound is None


def test_get_regime_marks_exact_when_no_sentinel_exists(monkeypatch):
    timestamps = [datetime(2026, 12, 29, 9, 15) + timedelta(minutes=3 * i) for i in range(4)]
    values = [-100.0, -100.0, -100.0, 100.0]
    database = object()
    engine, _, _ = _make_regime_engine(timestamps, database, values)
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", engine)

    response = historical_gex.get_regime(
        start=None, end=None, limit=3, _user=object(), db=database
    )

    assert response.regimes[0].regime == "NEGATIVE_GAMMA"
    assert response.regimes[0].regimeDurationIsLowerBound is False


def test_get_regime_does_not_propagate_uncertainty_to_later_transition(monkeypatch):
    # Deterministic chronological fixture:
    #   sentinel:    NEGATIVE
    #   context x4:  NEGATIVE
    #   window:      NEGATIVE, POSITIVE, NEGATIVE, NEGATIVE
    # The final two NEGATIVE records repeat the first regime label but live
    # in a later contiguous segment after the POSITIVE transition. They must
    # not inherit the initial segment's lower-bound certainty.
    timestamps = [datetime(2026, 12, 29, 9, 15) + timedelta(minutes=3 * i) for i in range(9)]
    values = [-100.0] * 6 + [100.0, -100.0, -100.0]
    database = object()
    engine, aggregated, regime_calls = _make_regime_engine(timestamps, database, values)
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", engine)

    response = historical_gex.get_regime(
        start=None, end=None, limit=4, _user=object(), db=database
    )

    # 1. The sentinel was actually selected and aggregated.
    assert timestamps[0] in aggregated
    # 2. The sentinel was successfully classified.
    assert any(len(call) == 1 for call in regime_calls)
    sentinel_call = [call for call in regime_calls if len(call) == 1][0]
    assert sentinel_call[0].regime == "NEGATIVE_GAMMA"
    # 3. It matches the first combined regime.
    combined_call = [call for call in regime_calls if len(call) > 1][0]
    assert combined_call[0].regime == "NEGATIVE_GAMMA"
    assert sentinel_call[0].regime == combined_call[0].regime

    # 9/10. Chronological order and only the requested window is returned.
    window_timestamps = [ts.isoformat() for ts in timestamps[-4:]]
    assert response.count == 4
    assert [regime.timestamp for regime in response.regimes] == window_timestamps

    initial, positive, returning, following = response.regimes

    # 4/5. First returned record belongs to the initial segment.
    assert initial.regime == "NEGATIVE_GAMMA"
    assert initial.regimeTransition is None
    assert initial.regimeDurationIsLowerBound is True

    # 6. Positive transition record is a new segment.
    assert positive.regime == "POSITIVE_GAMMA"
    assert positive.regimeTransition == "NEGATIVE_GAMMA→POSITIVE_GAMMA"
    assert positive.regimeDurationIsLowerBound is False

    # 7. Transition back to NEGATIVE is a new segment.
    assert returning.regime == "NEGATIVE_GAMMA"
    assert returning.regimeTransition == "POSITIVE_GAMMA→NEGATIVE_GAMMA"
    assert returning.regimeDurationIsLowerBound is False

    # 8. Following NEGATIVE continuation (same label, no new transition)
    # must NOT inherit the initial segment's lower-bound flag.
    assert following.regime == "NEGATIVE_GAMMA"
    assert following.regimeTransition is None
    assert following.regimeDurationIsLowerBound is False


def test_get_previous_timestamps_uses_database_side_limit():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db import Base
    from app.models import HistoricalGexSnapshot
    from app.services.historical_gex_analytics import GexAnalyticsEngine

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    base = datetime(2026, 12, 29, 9, 15)
    for i in range(6):
        db.add(
            HistoricalGexSnapshot(
                instrument_key="NIFTY",
                interval="3min",
                open_time=base + timedelta(minutes=3 * i),
                spot=25000.0,
                strike=25000.0,
                expiry="2026-12-29",
                option_type="CE",
                gamma=0.01,
                open_interest=100,
                option_price=100.0,
                raw_gex=1.0,
                signed_gex=1.0,
                calc_version="h_gex_v1",
                calculated_at=base + timedelta(minutes=3 * i),
                status="SUCCESS",
            )
        )

    # These rows must not be eligible for the SUCCESS history query.
    db.add(
        HistoricalGexSnapshot(
            instrument_key="NIFTY",
            interval="3min",
            open_time=base - timedelta(minutes=3),
            spot=25000.0,
            strike=25000.0,
            expiry="2026-12-29",
            option_type="CE",
            gamma=0.01,
            open_interest=100,
            option_price=100.0,
            raw_gex=1.0,
            signed_gex=1.0,
            calc_version="h_gex_v1",
            calculated_at=base - timedelta(minutes=3),
            status="EXCLUDED",
        )
    )
    db.add(
        HistoricalGexSnapshot(
            instrument_key="NIFTY",
            interval="3min",
            open_time=base - timedelta(minutes=6),
            spot=25000.0,
            strike=25000.0,
            expiry="2026-12-29",
            option_type="CE",
            gamma=0.01,
            open_interest=100,
            option_price=100.0,
            raw_gex=1.0,
            signed_gex=1.0,
            calc_version="other_version",
            calculated_at=base - timedelta(minutes=6),
            status="SUCCESS",
        )
    )
    db.commit()

    captured = {}

    def execute(stmt, *args, **kwargs):
        compiled = stmt.compile(dialect=engine.dialect)
        captured["sql"] = str(compiled)
        captured["params"] = dict(compiled.params)
        return original_execute(stmt, *args, **kwargs)

    original_execute = db.execute
    db.execute = execute

    analytics = GexAnalyticsEngine(db)
    assert analytics.get_previous_timestamps(base, limit=2) == []
    assert analytics.get_previous_timestamps(base + timedelta(minutes=3), limit=2) == [base]
    result = analytics.get_previous_timestamps(base + timedelta(minutes=15), limit=2)
    assert result == [base + timedelta(minutes=9), base + timedelta(minutes=12)]
    assert "LIMIT" in captured["sql"].upper()
    assert 2 in captured["params"].values()

    db.close()
    engine.dispose()
