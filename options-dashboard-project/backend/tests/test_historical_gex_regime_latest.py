"""Regression coverage for the bounded latest-window GEX regime endpoint."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import app.routers.historical_gex as historical_gex


def _make_regime_engine(timestamps, database, net_gex_values=None):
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
            return [
                SimpleNamespace(
                    timestamp=ts,
                    spot=25000.0,
                    net_gex=net_gex_by_timestamp[ts],
                )
                for ts in selected_timestamps
            ]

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
    assert aggregated == timestamps[1:5]
    assert aggregated == timestamps[-2 - 2:]
    assert aggregated == sorted(aggregated)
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

    class FakeAnalyticsEngine:
        def __init__(self, db):
            assert db is database

        def get_timestamps(self, start, end):
            return timestamps

        def aggregate_timestamps_bulk(self, selected_timestamps):
            selected.extend(selected_timestamps)
            return []

    database = object()
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", FakeAnalyticsEngine)

    response = historical_gex.get_history(
        start=None,
        end=None,
        limit=2,
        _user=object(),
        db=database,
    )

    assert selected == timestamps[-2:]
    assert selected == sorted(selected)
    assert response.count == 0
