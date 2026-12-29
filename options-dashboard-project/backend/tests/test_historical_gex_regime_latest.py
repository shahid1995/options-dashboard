"""Regression coverage for the bounded latest-window GEX regime endpoint."""
from datetime import datetime, timedelta

import app.routers.historical_gex as historical_gex


def test_get_regime_uses_latest_limit_but_preserves_chronological_order(monkeypatch):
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

        def compute_regime_series(self, aggregates):
            return []

    database = object()
    monkeypatch.setattr(historical_gex, "GexAnalyticsEngine", FakeAnalyticsEngine)

    response = historical_gex.get_regime(
        start=None,
        end=None,
        limit=2,
        _user=object(),
        db=database,
    )

    assert selected == timestamps[-2:]
    assert selected == sorted(selected)
    assert response.count == 0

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
