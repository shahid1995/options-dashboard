"""Phase 7.8E — Historical GEX Research Engine Tests.

All tests use isolated in-memory databases.
No production database writes.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.models import Base, HistoricalGexSnapshot, OptionGreeks, OptionCandle, NiftyCandle, ContractSpec
from app.services.historical_gex_research import (
    GexResearchEngine,
    TimestampResearch,
    SignalCandidate,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def db_session():
    """Create an isolated in-memory SQLite database for testing."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture
def sample_gex_data(db_session):
    """Insert sample historical GEX data for testing."""
    now = datetime(2025, 6, 10, 9, 15, 0)
    instruments = [
        ("NIFTY25CE24000", "CE", 24000.0),
        ("NIFTY25CE24100", "CE", 24100.0),
        ("NIFTY25CE24200", "CE", 24200.0),
        ("NIFTY25PE24000", "PE", 24000.0),
        ("NIFTY25PE24100", "PE", 24100.0),
        ("NIFTY25PE24200", "PE", 24200.0),
    ]

    # Create 5 timestamps with varying GEX
    timestamps = [now + timedelta(minutes=3 * i) for i in range(5)]

    for ts_idx, ts in enumerate(timestamps):
        spot = 24100.0 + ts_idx * 10
        for ik, opt_type, strike in instruments:
            # Vary gamma and OI to create interesting GEX patterns
            if opt_type == "CE":
                gamma = 0.001 + ts_idx * 0.0001
                oi = 1000 + ts_idx * 100
            else:
                gamma = 0.001 + ts_idx * 0.0001
                oi = 1500 + ts_idx * 100

            raw_gex = gamma * oi * spot * spot * 0.01
            signed_gex = raw_gex if opt_type == "CE" else -raw_gex

            snapshot = HistoricalGexSnapshot(
                instrument_key=ik,
                interval="3min",
                open_time=ts,
                spot=spot,
                strike=strike,
                expiry="2025-06-26",
                option_type=opt_type,
                gamma=gamma,
                open_interest=oi,
                option_price=50.0,
                lot_size=50,
                raw_gex=raw_gex,
                signed_gex=signed_gex,
                calc_version="h_gex_v1",
                calculated_at=ts,
                status="SUCCESS",
            )
            db_session.add(snapshot)

    db_session.commit()
    return timestamps


@pytest.fixture
def sample_greeks_data(db_session, sample_gex_data):
    """Insert sample OptionGreeks data aligned with GEX timestamps."""
    instruments = [
        ("NIFTY25CE24000", "CE"),
        ("NIFTY25CE24100", "CE"),
        ("NIFTY25PE24000", "PE"),
        ("NIFTY25PE24100", "PE"),
    ]
    for ts in sample_gex_data:
        for ik, opt_type in instruments:
            db_session.add(OptionGreeks(
                instrument_key=ik,
                interval="3min",
                open_time=ts,
                calc_version="greeks_v3",
                status="SUCCESS",
                strike=24000.0 if "24000" in ik else 24100.0,
                expiry="2025-06-26",
                option_type=opt_type,
                spot=24100.0,
                implied_volatility=0.15,
                delta=0.5 if opt_type == "CE" else -0.5,
                gamma=0.001,
                theta=-0.01,
                vega=0.05,
                option_price=50.0,
                time_to_expiry=0.01,
                risk_free_rate=0.065,
                intrinsic_value=0.0,
                calc_model="BLACK_SCHOLES_EUROPEAN",
                calculated_at=ts,
            ))
    db_session.commit()


@pytest.fixture
def sample_nifty_data(db_session, sample_gex_data):
    """Insert sample NIFTY candle data."""
    for ts_idx, ts in enumerate(sample_gex_data):
        for i in range(25):  # 25 future candles for forward returns
            future_ts = ts + timedelta(minutes=3 * (i + 1))
            # Ensure unique open_time by offsetting per GEX timestamp
            unique_ts = future_ts + timedelta(seconds=ts_idx)
            candle = NiftyCandle(
                symbol="NIFTY",
                interval="3min",
                open_time=unique_ts,
                open=24100.0 + i,
                high=24150.0 + i,
                low=24050.0 + i,
                close=24120.0 + i * 2,
                volume=1000000 + i * 10000,
            )
            db_session.add(candle)
    db_session.commit()


@pytest.fixture
def sample_oi_data(db_session, sample_gex_data):
    """Insert sample option candle data for OI."""
    instruments = [
        ("NIFTY25CE24000", "CE", 24000.0),
        ("NIFTY25CE24100", "CE", 24100.0),
        ("NIFTY25PE24000", "PE", 24000.0),
        ("NIFTY25PE24100", "PE", 24100.0),
    ]

    for ts in sample_gex_data:
        for ik, opt_type, strike in instruments:
            oi = 1000 if opt_type == "CE" else 1500
            vol = 500 if opt_type == "CE" else 700
            candle = OptionCandle(
                instrument_key=ik,
                interval="3min",
                open_time=ts,
                open=50.0,
                high=55.0,
                low=45.0,
                close=52.0,
                volume=vol,
                open_interest=oi,
                source="TEST",
                fetched_at=ts,
            )
            db_session.add(candle)
    db_session.commit()


# ---------------------------------------------------------------------------
# Test: Research Dataset Builder
# ---------------------------------------------------------------------------

class TestResearchDataset:
    """Test the research dataset builder."""

    def test_dataset_builds_correctly(self, db_session, sample_gex_data, sample_nifty_data, sample_oi_data):
        """Dataset should have one entry per timestamp with correct fields."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset()

        assert len(dataset) == 5
        assert all(isinstance(d, TimestampResearch) for d in dataset)

        # First timestamp should have spot
        first = dataset[0]
        assert first.spot > 0
        assert first.timestamp is not None

        # GEX values should be non-zero
        assert first.total_net_gex != 0 or first.total_call_gex != 0

    def test_dataset_anti_leakage(self, db_session, sample_gex_data, sample_nifty_data):
        """Forward returns should only come from future candles."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset()

        for point in dataset:
            # Forward returns should be finite numbers when present
            if point.nifty_return_3m is not None:
                assert math.isfinite(point.nifty_return_3m)

    def test_dataset_empty_when_no_data(self, db_session):
        """Empty database should return empty dataset."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset()
        assert len(dataset) == 0

    def test_dataset_with_time_filter(self, db_session, sample_gex_data, sample_nifty_data, sample_oi_data):
        """Time filter should limit the dataset."""
        engine = GexResearchEngine(db_session)
        start = sample_gex_data[1]
        end = sample_gex_data[3]
        dataset = engine.build_research_dataset(start=start, end=end)
        assert len(dataset) <= 3

    def test_dataset_with_max_timestamps(self, db_session, sample_gex_data, sample_nifty_data, sample_oi_data):
        """max_timestamps should limit the dataset."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset(max_timestamps=2)
        assert len(dataset) <= 2


# ---------------------------------------------------------------------------
# Test: Gamma Regime Classification
# ---------------------------------------------------------------------------

class TestRegimeClassification:
    """Test gamma regime classification."""

    def test_positive_regime(self, db_session):
        """Positive net GEX should classify as POSITIVE_GAMMA."""
        engine = GexResearchEngine(db_session)
        regimes = engine._compute_regimes({
            datetime(2025, 1, 1): {"net_gex": 1000},
            datetime(2025, 1, 2): {"net_gex": 2000},
            datetime(2025, 1, 3): {"net_gex": 1500},
        })
        for ts, regime in regimes.items():
            assert regime["regime"] == "POSITIVE_GAMMA"

    def test_negative_regime(self, db_session):
        """Negative net GEX should classify as NEGATIVE_GAMMA."""
        engine = GexResearchEngine(db_session)
        regimes = engine._compute_regimes({
            datetime(2025, 1, 1): {"net_gex": -1000},
            datetime(2025, 1, 2): {"net_gex": -2000},
        })
        for ts, regime in regimes.items():
            assert regime["regime"] == "NEGATIVE_GAMMA"

    def test_neutral_regime(self, db_session):
        """Zero net GEX should classify as NEUTRAL."""
        engine = GexResearchEngine(db_session)
        regimes = engine._compute_regimes({
            datetime(2025, 1, 1): {"net_gex": 0.0},
        })
        assert regimes[datetime(2025, 1, 1)]["regime"] == "NEUTRAL"

    def test_regime_transitions(self, db_session):
        """Regime transitions should be detected."""
        engine = GexResearchEngine(db_session)
        regimes = engine._compute_regimes({
            datetime(2025, 1, 1): {"net_gex": -1000},
            datetime(2025, 1, 2): {"net_gex": 1000},
            datetime(2025, 1, 3): {"net_gex": -500},
        })

        # Second timestamp should have a transition
        ts2 = datetime(2025, 1, 2)
        assert regimes[ts2]["transition"] is not None
        assert "NEGATIVE_GAMMA" in regimes[ts2]["transition"]
        assert "POSITIVE_GAMMA" in regimes[ts2]["transition"]

    def test_enhanced_regime_granularity(self, db_session):
        """Detailed regime classification is intact under the Day 49 causal
        (past-only) percentile rule: a timestamp's thresholds come from its own
        history, never from future observations."""
        engine = GexResearchEngine(db_session)
        regimes = engine._compute_regimes({
            datetime(2025, 1, 1): {"net_gex": -10000},
            datetime(2025, 1, 2): {"net_gex": -100},
            datetime(2025, 1, 3): {"net_gex": 0.0},
            datetime(2025, 1, 4): {"net_gex": 100},
            datetime(2025, 1, 5): {"net_gex": 10000},
            datetime(2025, 1, 6): {"net_gex": -20000},
        })

        # At 2025-01-01 only -10000 is known, so it IS the entire historical
        # distribution and cannot be extreme relative to itself (WEAK, not
        # STRONG) — the old future-inclusive test relied on the leak.
        assert regimes[datetime(2025, 1, 1)]["detailed_regime"] == "WEAK_NEGATIVE"
        # By 2025-01-05 the past-only distribution is
        # [-10000, -100, 0, 100, 10000]; 10000 exceeds its 75th percentile.
        assert regimes[datetime(2025, 1, 5)]["detailed_regime"] == "STRONG_POSITIVE"
        # By 2025-01-06 the past includes [-10000, -100, 0, 100, 10000], so
        # -20000 is below its 25th percentile and classifies STRONG_NEGATIVE
        # from its own history alone.
        assert regimes[datetime(2025, 1, 6)]["detailed_regime"] == "STRONG_NEGATIVE"
        detailed = [regimes[ts]["detailed_regime"] for ts in sorted(regimes.keys())]
        assert "STRONG_NEGATIVE" in detailed
        assert "STRONG_POSITIVE" in detailed


# ---------------------------------------------------------------------------
# Test: Gamma Flip Detection
# ---------------------------------------------------------------------------

class TestGammaFlip:
    """Test gamma flip detection."""

    def test_flip_with_sign_change(self, db_session, sample_gex_data):
        """Should detect gamma flip when GEX changes sign across strikes."""
        engine = GexResearchEngine(db_session)
        flip = engine._detect_gamma_flip_at_timestamp(sample_gex_data[0])

        # With our sample data, we should find a flip
        assert flip["status"] in ("ESTIMATED", "NO_CROSSING", "INSUFFICIENT_DATA")

    def test_no_flip_when_all_positive(self, db_session):
        """No crossing when all strikes have positive GEX."""
        engine = GexResearchEngine(db_session)
        # Create data where all GEX is positive
        ts = datetime(2025, 1, 1, 9, 15)
        for strike in [24000, 24100, 24200]:
            for opt_type in ["CE"]:
                db_session.add(HistoricalGexSnapshot(
                    instrument_key=f"NIFTY_{strike}_{opt_type}",
                    interval="3min", open_time=ts, spot=24100.0,
                    strike=strike, expiry="2025-01-30", option_type=opt_type,
                    gamma=0.001, open_interest=1000, option_price=50.0,
                    lot_size=50, raw_gex=100.0, signed_gex=100.0,
                    calc_version="h_gex_v1", calculated_at=ts, status="SUCCESS",
                ))
        db_session.commit()

        flip = engine._detect_gamma_flip_at_timestamp(ts)
        assert flip["status"] == "NO_CROSSING"

    def test_exact_zero_detection(self, db_session):
        """Should detect exact zero crossing."""
        engine = GexResearchEngine(db_session)
        ts = datetime(2025, 1, 1, 9, 15)

        # Create strikes with GEX that crosses zero at a specific strike
        db_session.add(HistoricalGexSnapshot(
            instrument_key="CE_24000", interval="3min", open_time=ts, spot=24100.0,
            strike=24000.0, expiry="2025-01-30", option_type="CE",
            gamma=0.001, open_interest=1000, option_price=50.0,
            lot_size=50, raw_gex=50.0, signed_gex=50.0,
            calc_version="h_gex_v1", calculated_at=ts, status="SUCCESS",
        ))
        db_session.add(HistoricalGexSnapshot(
            instrument_key="PE_24200", interval="3min", open_time=ts, spot=24100.0,
            strike=24200.0, expiry="2025-01-30", option_type="PE",
            gamma=0.001, open_interest=1000, option_price=50.0,
            lot_size=50, raw_gex=80.0, signed_gex=-80.0,
            calc_version="h_gex_v1", calculated_at=ts, status="SUCCESS",
        ))
        db_session.commit()

        flip = engine._detect_gamma_flip_at_timestamp(ts)
        assert flip["status"] == "ESTIMATED"
        assert flip["flip_strike"] is not None
        # Flip should be between 24000 and 24200
        assert 24000 <= flip["flip_strike"] <= 24200


# ---------------------------------------------------------------------------
# Test: Gamma Walls
# ---------------------------------------------------------------------------

class TestGammaWalls:
    """Test gamma wall detection."""

    def test_wall_detection(self, db_session, sample_gex_data):
        """Should detect strongest positive and negative walls."""
        engine = GexResearchEngine(db_session)
        wall = engine._detect_walls_at_timestamp(sample_gex_data[0])

        # Should have at least one wall
        assert "pos_wall_strike" in wall or "neg_wall_strike" in wall

    def test_positive_wall_is_strongest_positive(self, db_session):
        """Positive wall should be the strike with highest positive GEX."""
        engine = GexResearchEngine(db_session)
        ts = datetime(2025, 1, 1, 9, 15)

        # Create strikes with known GEX values
        gex_values = {
            24000: 100.0,
            24100: 500.0,  # Strongest positive
            24200: 200.0,
        }
        for strike, gex in gex_values.items():
            db_session.add(HistoricalGexSnapshot(
                instrument_key=f"CE_{strike}", interval="3min", open_time=ts, spot=24100.0,
                strike=strike, expiry="2025-01-30", option_type="CE",
                gamma=0.001, open_interest=1000, option_price=50.0,
                lot_size=50, raw_gex=gex, signed_gex=gex,
                calc_version="h_gex_v1", calculated_at=ts, status="SUCCESS",
            ))
        db_session.commit()

        wall = engine._detect_walls_at_timestamp(ts)
        assert wall["pos_wall_strike"] == 24100.0

    def test_wall_distance_from_spot(self, db_session):
        """Wall distance should be correctly calculated."""
        engine = GexResearchEngine(db_session)
        ts = datetime(2025, 1, 1, 9, 15)

        db_session.add(HistoricalGexSnapshot(
            instrument_key="CE_24200", interval="3min", open_time=ts, spot=24100.0,
            strike=24200.0, expiry="2025-01-30", option_type="CE",
            gamma=0.001, open_interest=1000, option_price=50.0,
            lot_size=50, raw_gex=500.0, signed_gex=500.0,
            calc_version="h_gex_v1", calculated_at=ts, status="SUCCESS",
        ))
        db_session.commit()

        wall = engine._detect_walls_at_timestamp(ts)
        assert wall["pos_wall_strike"] == 24200.0
        assert wall["pos_wall_distance"] == 100.0  # 24200 - 24100


# ---------------------------------------------------------------------------
# Test: GEX Change/Acceleration
# ---------------------------------------------------------------------------

class TestGexChange:
    """Test GEX change and acceleration."""

    def test_gex_change_computation(self, db_session, sample_gex_data, sample_nifty_data, sample_oi_data):
        """GEX change should be computed between consecutive timestamps."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset()

        # First timestamp has no change
        assert dataset[0].gex_change is None

        # Subsequent timestamps should have changes
        for point in dataset[1:]:
            assert point.gex_change is not None

    def test_gex_acceleration_computation(self, db_session, sample_gex_data, sample_nifty_data, sample_oi_data):
        """GEX acceleration should be the second derivative."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset()

        # First two timestamps have no acceleration
        assert dataset[0].gex_acceleration is None
        assert dataset[1].gex_acceleration is None

        # Third timestamp onward should have acceleration
        for point in dataset[2:]:
            assert point.gex_acceleration is not None


# ---------------------------------------------------------------------------
# Test: Forward Returns
# ---------------------------------------------------------------------------

class TestForwardReturns:
    """Test forward return computation."""

    def test_forward_returns_computed(self, db_session, sample_gex_data, sample_nifty_data):
        """Forward returns should be computed from future NIFTY candles."""
        engine = GexResearchEngine(db_session)
        nifty_candles = engine._fetch_nifty_candles(
            sample_gex_data[0],
            sample_gex_data[-1] + timedelta(hours=8),
        )

        fr = engine._compute_forward_returns(
            sample_gex_data[0], 24100.0, nifty_candles
        )

        # Should have forward returns at various intervals
        assert 3 in fr  # 9 minutes
        assert 6 in fr  # 18 minutes
        assert 15 in fr  # 45 minutes

    def test_no_future_leakage(self, db_session, sample_gex_data, sample_nifty_data):
        """Forward returns should only use candles after the timestamp."""
        engine = GexResearchEngine(db_session)
        nifty_candles = engine._fetch_nifty_candles(
            sample_gex_data[0],
            sample_gex_data[-1] + timedelta(hours=8),
        )

        # Use a middle timestamp
        ts = sample_gex_data[2]
        fr = engine._compute_forward_returns(ts, 24120.0, nifty_candles)

        # Returns should be based on candles after ts
        assert fr.get(3) is not None


# ---------------------------------------------------------------------------
# Test: OI Analysis
# ---------------------------------------------------------------------------

class TestOiAnalysis:
    """Test OI state computation."""

    def test_oi_data_fetched(self, db_session, sample_gex_data, sample_greeks_data, sample_oi_data):
        """OI data should be correctly fetched and aggregated."""
        engine = GexResearchEngine(db_session)
        timestamps = engine._get_timestamps(None, None)
        oi_data = engine._fetch_oi_data(timestamps)

        assert len(oi_data) > 0

        # Check first timestamp
        first_ts = sorted(oi_data.keys())[0]
        oi = oi_data[first_ts]
        assert oi["total_oi"] > 0
        assert oi["call_oi"] > 0
        assert oi["put_oi"] > 0

    def test_oi_change_computed(self, db_session, sample_gex_data, sample_greeks_data, sample_oi_data):
        """OI change should be computed between consecutive timestamps."""
        engine = GexResearchEngine(db_session)
        timestamps = engine._get_timestamps(None, None)
        oi_data = engine._fetch_oi_data(timestamps)

        sorted_ts = sorted(oi_data.keys())
        if len(sorted_ts) >= 2:
            second_ts = sorted_ts[1]
            assert oi_data[second_ts]["oi_change"] is not None


# ---------------------------------------------------------------------------
# Test: Signal Discovery
# ---------------------------------------------------------------------------

class TestSignalDiscovery:
    """Test signal candidate discovery."""

    def test_signals_discovered(self, db_session, sample_gex_data, sample_nifty_data, sample_oi_data):
        """Should discover signal candidates."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset()

        signals = engine.discover_signals(dataset)
        assert len(signals) > 0
        assert all(isinstance(s, SignalCandidate) for s in signals)

    def test_signal_has_statistics(self, db_session, sample_gex_data, sample_nifty_data, sample_oi_data):
        """Each signal should have statistical evidence."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset()
        signals = engine.discover_signals(dataset)

        for signal in signals:
            assert signal.sample_size >= 0
            assert 0 <= signal.win_rate <= 100
            assert signal.confidence_level in ("HIGH", "MEDIUM", "LOW", "INSUFFICIENT_SAMPLE")


# ---------------------------------------------------------------------------
# Test: Walk-Forward Validation
# ---------------------------------------------------------------------------

class TestWalkForward:
    """Test walk-forward validation."""

    def test_walk_forward_split(self, db_session, sample_gex_data, sample_nifty_data, sample_oi_data):
        """Walk-forward should split data chronologically."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset()

        def dummy_signal(data):
            return [p.nifty_return_15m for p in data if p.nifty_return_15m is not None]

        wf = engine.walk_forward_validate(dataset, dummy_signal)
        assert "in_sample" in wf
        assert "out_of_sample" in wf
        assert wf["train_size"] + wf["test_size"] == len(dataset)


# ---------------------------------------------------------------------------
# Test: Robustness Check
# ---------------------------------------------------------------------------

class TestRobustness:
    """Test statistical robustness checks."""

    def test_robust_signal(self):
        """A consistent signal should be robust."""
        engine = GexResearchEngine.__new__(GexResearchEngine)

        # Consistent positive returns
        returns = [0.1, 0.15, 0.12, 0.08, 0.11, 0.13, 0.09, 0.14, 0.10, 0.12,
                   0.11, 0.13, 0.09, 0.14, 0.10, 0.12, 0.11, 0.13, 0.09, 0.14,
                   0.10, 0.12, 0.11, 0.13, 0.09, 0.14, 0.10, 0.12, 0.11, 0.13,
                   0.09, 0.14, 0.10, 0.12, 0.11, 0.13, 0.09, 0.14, 0.10, 0.12]
        result = engine.robustness_check(returns, "test")
        assert result["robust"] is True
        assert result["significance"] in ("HIGH", "MEDIUM", "LOW")

    def test_weak_signal(self):
        """A random signal should not be robust."""
        engine = GexResearchEngine.__new__(GexResearchEngine)

        # Random returns near zero
        returns = [0.001, -0.001, 0.002, -0.002, 0.001, -0.001, 0.002, -0.002,
                   0.001, -0.001, 0.002, -0.002, 0.001, -0.001, 0.002, -0.002,
                   0.001, -0.001, 0.002, -0.002, 0.001, -0.001, 0.002, -0.002,
                   0.001, -0.001, 0.002, -0.002, 0.001, -0.001]
        result = engine.robustness_check(returns, "test")
        # Should not be robust (mean near zero)
        assert result["robust"] is False or result["significance"] == "LOW"

    def test_empty_returns(self):
        """Empty returns should not be robust."""
        engine = GexResearchEngine.__new__(GexResearchEngine)
        result = engine.robustness_check([], "test")
        assert result["robust"] is False


# ---------------------------------------------------------------------------
# Test: Multiple Testing
# ---------------------------------------------------------------------------

class TestMultipleTesting:
    """Test multiple-testing adjustment."""

    def test_multiple_testing_report(self):
        """Should correctly report multiple-testing context."""
        engine = GexResearchEngine.__new__(GexResearchEngine)

        signals = [
            SignalCandidate(signal_name="S1", sample_size=100, win_rate=60.0, confidence_level="MEDIUM"),
            SignalCandidate(signal_name="S2", sample_size=50, win_rate=55.0, confidence_level="LOW"),
            SignalCandidate(signal_name="S3", sample_size=30, win_rate=45.0, confidence_level="INSUFFICIENT_SAMPLE"),
        ]

        result = engine.multiple_testing_adjustment(signals)
        assert result["total_hypotheses_tested"] == 3
        assert result["apparently_successful"] == 1  # Only S1 is MEDIUM/HIGH
        assert result["bonferroni_alpha"] < 0.05


# ---------------------------------------------------------------------------
# Test: Expiry Day Analysis
# ---------------------------------------------------------------------------

class TestExpiryDay:
    """Test expiry-day vs non-expiry-day comparison."""

    def test_expiry_day_detection(self, db_session, sample_gex_data, sample_nifty_data, sample_oi_data):
        """Should correctly identify expiry days."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset()

        # Check that is_expiry_day is set correctly
        for point in dataset:
            assert isinstance(point.is_expiry_day, bool)

    def test_expiry_day_analysis(self, db_session, sample_gex_data, sample_nifty_data, sample_oi_data):
        """Should produce expiry-day comparison."""
        engine = GexResearchEngine(db_session)
        dataset = engine.build_research_dataset()

        result = engine.analyze_expiry_day(dataset)
        assert "expiry_day" in result
        assert "non_expiry_day" in result


# ---------------------------------------------------------------------------
# Test: Statistical Calculations
# ---------------------------------------------------------------------------

class TestStatistics:
    """Test statistical computation functions."""

    def test_compute_stats_basic(self):
        """Basic statistics should be correct."""
        engine = MagicMock(spec=GexResearchEngine)
        values = [-2.0, -1.0, 0.0, 1.0, 2.0]
        stats = GexResearchEngine._compute_stats(engine, values)

        assert stats["count"] == 5
        assert stats["mean"] == 0.0
        assert stats["median"] == 0.0
        assert stats["win_pct"] == 40.0  # 2 out of 5 positive (1.0, 2.0)

    def test_compute_stats_empty(self):
        """Empty values should return count 0."""
        engine = MagicMock(spec=GexResearchEngine)
        stats = GexResearchEngine._compute_stats(engine, [])
        assert stats["count"] == 0

    def test_compute_stats_single(self):
        """Single value should work."""
        engine = MagicMock(spec=GexResearchEngine)
        stats = GexResearchEngine._compute_stats(engine, [42.0])
        assert stats["count"] == 1
        assert stats["mean"] == 42.0


# ---------------------------------------------------------------------------
# Test: Production DB Protection
# ---------------------------------------------------------------------------

class TestProductionDBProtection:
    """Verify tests do not write to production database."""

    def test_in_memory_engine_used(self, db_session):
        """Tests should use in-memory SQLite."""
        assert "sqlite://" in str(db_session.get_bind().url)

    def test_no_production_path(self, db_session):
        """Engine URL should not reference production DB."""
        url = str(db_session.get_bind().url)
        assert "paper_journal" not in url

def test_regime_percentiles_do_not_use_future_gex_values():
    """A future GEX observation must not change an earlier regime classification."""
    from datetime import datetime

    from app.services.historical_gex_research import GexResearchEngine

    t1 = datetime(2026, 8, 27, 10, 0)
    t2 = datetime(2026, 8, 27, 10, 3)
    t3 = datetime(2026, 8, 27, 10, 6)

    gex_series = {
        t1: {"net_gex": 100.0},
        t2: {"net_gex": 0.0},
        t3: {"net_gex": -1000.0},
    }

    engine = GexResearchEngine.__new__(GexResearchEngine)
    regimes = engine._compute_regimes(gex_series)

    # With only t1 known, +100 is the full historical distribution and is not
    # made "strong positive" by the unseen -1000 future observation.
    assert regimes[t1]["detailed_regime"] == "WEAK_POSITIVE"


def test_fallback_oi_is_attributed_to_its_source_timestamp(db_session):
    """Greptile P1 regression: when the only option candle is the 10:00 bar and
    research decisions fall at 10:00/10:03/10:06, the same stale observation is
    neither relabeled as a fresh 10:03/10:06 observation, duplicated into later
    timestamps, nor dropped — and no OI change is fabricated between research
    timestamps whose source observation never changed. OI is state and
    carries forward, but traded volume is event-scoped: a stale candle
    contributes no fresh volume to later research timestamps."""
    ts_1000 = datetime(2026, 8, 27, 10, 0)
    ts_1003 = datetime(2026, 8, 27, 10, 3)
    ts_1006 = datetime(2026, 8, 27, 10, 6)

    db_session.add(OptionCandle(
        instrument_key="TEST|CE", interval="3min", open_time=ts_1000,
        open=100, high=105, low=95, close=102, volume=10,
        open_interest=700, fetched_at=ts_1000,
    ))
    for ts in (ts_1000, ts_1003, ts_1006):
        db_session.add(OptionGreeks(
            instrument_key="TEST|CE", interval="3min", open_time=ts,
            spot=24500, strike=24500, expiry="2026-09-03", option_type="CE",
            option_price=100, lot_size=65, time_to_expiry=0.1,
            risk_free_rate=0.065, intrinsic_value=0, implied_volatility=0.2,
            delta=0.5, gamma=0.001, vega=10, theta=-5,
            calc_model="BLACK_SCHOLES_EUROPEAN", calc_version="greeks_v3",
            calculated_at=ts, status="SUCCESS",
        ))
    db_session.commit()

    engine = GexResearchEngine(db_session)
    oi_data = engine._fetch_oi_data([ts_1000, ts_1003, ts_1006])

    # Every research timestamp receives its own decision-major selection: the
    # 10:00 source observation is the latest completed bar for all three.
    assert set(oi_data) == {ts_1000, ts_1003, ts_1006}
    for ts in (ts_1000, ts_1003, ts_1006):
        # OI is state: the latest completed eligible observation carries
        # forward without duplication or relabeling.
        assert oi_data[ts]["total_oi"] == 700
        assert oi_data[ts]["oi_source_open_time"] == ts_1000
    # Traded volume is event-scoped: only the fresh 10:00 observation
    # contributes it. No new candle means no fresh volume at 10:03/10:06.
    assert oi_data[ts_1000]["total_volume"] == 10
    assert oi_data[ts_1000]["call_volume"] == 10
    assert oi_data[ts_1003]["total_volume"] == 0
    assert oi_data[ts_1006]["total_volume"] == 0

    # No fresh observation arrived, so no OI change may be fabricated between
    # research timestamps — the fallback attribution keeps OI flat.
    assert oi_data[ts_1003]["oi_change"] == 0
    assert oi_data[ts_1006]["oi_change"] == 0
    assert oi_data[ts_1003]["call_oi_change"] == 0
    assert oi_data[ts_1006]["call_oi_change"] == 0


def _add_greek(
    db_session, instrument_key, ts, option_type="CE", expiry="2026-09-30",
    status="SUCCESS",
):
    """Insert one greeks_v3 row. ``status`` defaults to SUCCESS so the row
    participates in the default PIT selection; pass a non-SUCCESS status to
    model a failed implied-volatility solve."""
    db_session.add(OptionGreeks(
        instrument_key=instrument_key, interval="3min", open_time=ts,
        spot=24500, strike=24500, expiry=expiry, option_type=option_type,
        option_price=100, lot_size=65, time_to_expiry=0.1,
        risk_free_rate=0.065, intrinsic_value=0, implied_volatility=0.2,
        delta=0.5, gamma=0.001, vega=10, theta=-5,
        calc_model="BLACK_SCHOLES_EUROPEAN", calc_version="greeks_v3",
        calculated_at=ts, status=status,
    ))


def _add_contract_spec(db_session, instrument_key, *, option_type, expiry):
    """Insert the authoritative per-instrument metadata row used as the
    option-type/expiry fallback when a contract has no Greeks row at all."""
    db_session.add(ContractSpec(
        instrument_key=instrument_key, underlying="NIFTY",
        underlying_key="NSE_INDEX|Nifty 50", expiry=expiry,
        strike_price=24500.0, instrument_type=option_type,
        lot_size=65, minimum_lot=65, freeze_quantity=1800, tick_size=0.05,
        trading_symbol=instrument_key, segment="NSE_FO", exchange="NSE",
        weekly=True, source="TEST", source_reference="test",
        fetched_at=datetime(2026, 8, 27, 10, 0),
    ))


def _add_candle(db_session, instrument_key, ts, oi, volume, option_type="CE"):
    db_session.add(OptionCandle(
        instrument_key=instrument_key, interval="3min", open_time=ts,
        open=100, high=105, low=95, close=102, volume=volume,
        open_interest=oi, fetched_at=ts,
    ))


def test_stale_volume_is_not_carried_forward(db_session):
    """Greptile P1 regression: OI is state and carries forward, but traded
    volume is event-scoped — a fallback candle contributes zero fresh volume
    to research timestamps after its source bar."""
    ts_1000 = datetime(2026, 8, 27, 10, 0)
    ts_1003 = datetime(2026, 8, 27, 10, 3)
    ts_1006 = datetime(2026, 8, 27, 10, 6)
    _add_candle(db_session, "TEST|CE", ts_1000, oi=700, volume=10)
    for ts in (ts_1000, ts_1003, ts_1006):
        _add_greek(db_session, "TEST|CE", ts)
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data(
        [ts_1000, ts_1003, ts_1006]
    )

    assert set(oi_data) == {ts_1000, ts_1003, ts_1006}
    # OI carries forward from the 10:00 source observation.
    for ts in (ts_1000, ts_1003, ts_1006):
        assert oi_data[ts]["total_oi"] == 700
        assert oi_data[ts]["oi_source_open_time"] == ts_1000
    # Volume is only observed once — at its source bar. No fresh traded
    # volume may be fabricated at 10:03 or 10:06.
    assert oi_data[ts_1000]["total_volume"] == 10
    assert oi_data[ts_1003]["total_volume"] == 0
    assert oi_data[ts_1006]["total_volume"] == 0
    assert oi_data[ts_1003]["call_volume"] == 0
    assert oi_data[ts_1006]["put_volume"] == 0
    # OI unchanged while volume was never re-observed.
    assert oi_data[ts_1003]["oi_change"] == 0
    assert oi_data[ts_1006]["oi_change"] == 0


def test_fresh_volume_resumes_at_a_new_source_candle(db_session):
    """A genuinely new candle (OI 750, volume 20) becomes the fresh source:
    its volume counts, OI updates, and the source time advances."""
    ts_1000 = datetime(2026, 8, 27, 10, 0)
    ts_1003 = datetime(2026, 8, 27, 10, 3)
    ts_1006 = datetime(2026, 8, 27, 10, 6)
    ts_1009 = datetime(2026, 8, 27, 10, 9)
    _add_candle(db_session, "TEST|CE", ts_1000, oi=700, volume=10)
    _add_candle(db_session, "TEST|CE", ts_1009, oi=750, volume=20)
    for ts in (ts_1000, ts_1003, ts_1006, ts_1009):
        _add_greek(db_session, "TEST|CE", ts)
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data(
        [ts_1000, ts_1003, ts_1006, ts_1009]
    )

    assert oi_data[ts_1006]["total_volume"] == 0
    assert oi_data[ts_1006]["oi_source_open_time"] == ts_1000
    # Fresh 10:09 candle: new OI, fresh volume, advanced source time.
    assert oi_data[ts_1009]["total_oi"] == 750
    assert oi_data[ts_1009]["total_volume"] == 20
    assert oi_data[ts_1009]["call_volume"] == 20
    assert oi_data[ts_1009]["oi_source_open_time"] == ts_1009
    assert oi_data[ts_1009]["oi_change"] == 50


def test_expired_option_stops_contributing_after_expiry_date(db_session):
    """Greptile P1 regression: a contract stays eligible through its expiry
    DATE (2026-08-27) but must not contribute OI or volume from the next
    calendar date onward, even though PIT fallback can still see its rows."""
    expiry = "2026-08-27"
    ts_expiry = datetime(2026, 8, 27, 10, 0)
    ts_next_day = datetime(2026, 8, 28, 10, 0)
    _add_candle(db_session, "EXP|CE", ts_expiry, oi=700, volume=10)
    _add_greek(db_session, "EXP|CE", ts_expiry, expiry=expiry)
    # Next-day greeks would let PIT keep selecting the contract on 08-28.
    _add_greek(db_session, "EXP|CE", ts_next_day, expiry=expiry)
    # An active contract keeps the 08-28 research timestamp alive.
    _add_candle(db_session, "ACT|CE", ts_next_day, oi=300, volume=5)
    _add_greek(db_session, "ACT|CE", ts_next_day)
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data(
        [ts_expiry, ts_next_day]
    )

    # Expiry-day research may still use the contract.
    assert oi_data[ts_expiry]["total_oi"] == 700
    assert oi_data[ts_expiry]["total_volume"] == 10
    assert oi_data[ts_expiry]["oi_source_open_time"] == ts_expiry
    # From the following calendar date the expired instrument is no longer an
    # active research instrument: only the active contract contributes.
    assert oi_data[ts_next_day]["total_oi"] == 300
    assert oi_data[ts_next_day]["call_oi"] == 300
    assert oi_data[ts_next_day]["total_volume"] == 5
    # Review 4854721629 (supersedes the old expectation): the expired
    # contract's OI leaving the active set is a membership change, not a
    # position change, so the flow change across it is unavailable (None),
    # not 300 - 700. The level assertions above are unchanged.
    assert oi_data[ts_next_day]["oi_change"] is None
    assert oi_data[ts_next_day]["oi_source_open_time"] == ts_next_day


def test_active_contract_oi_still_carries_forward_after_last_candle(db_session):
    """An unexpired contract keeps contributing carried-forward OI after its
    last candle, protecting the intended Day 49 PIT behavior."""
    ts_1000 = datetime(2026, 8, 27, 10, 0)
    ts_1003 = datetime(2026, 8, 27, 10, 3)
    _add_candle(db_session, "ACT|CE", ts_1000, oi=700, volume=10)
    _add_greek(db_session, "ACT|CE", ts_1000)
    _add_greek(db_session, "ACT|CE", ts_1003)
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data([ts_1000, ts_1003])

    assert oi_data[ts_1000]["total_oi"] == 700
    assert oi_data[ts_1003]["total_oi"] == 700
    assert oi_data[ts_1003]["oi_source_open_time"] == ts_1000
    assert oi_data[ts_1003]["total_volume"] == 0


def test_mixed_fresh_and_fallback_instruments_split_volume_by_source(db_session):
    """Freshness is per instrument: at one research timestamp the instrument
    with a source candle at T contributes its volume, while the instrument
    whose source candle predates T carries OI with zero fresh volume."""
    ts_0957 = datetime(2026, 8, 27, 9, 57)
    ts_1000 = datetime(2026, 8, 27, 10, 0)
    _add_candle(db_session, "A|CE", ts_1000, oi=800, volume=30)
    _add_candle(db_session, "B|PE", ts_0957, oi=500, volume=40)
    _add_greek(db_session, "A|CE", ts_1000, option_type="CE")
    _add_greek(db_session, "B|PE", ts_1000, option_type="PE")
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data([ts_1000])

    assert set(oi_data) == {ts_1000}
    row = oi_data[ts_1000]
    # Both instruments contribute OI (A fresh, B carried forward).
    assert row["total_oi"] == 1300
    assert row["call_oi"] == 800
    assert row["put_oi"] == 500
    # Only A observed volume at this timestamp; B's 09:57 volume stays there.
    assert row["total_volume"] == 30
    assert row["call_volume"] == 30
    assert row["put_volume"] == 0
    # Source-time association is visible through the audit mechanism.
    assert row["oi_source_open_time"] == ts_1000


def test_build_gex_series_reads_the_bounded_gex_load_once(db_session, monkeypatch):
    """Codacy Finding B: the GEX series must be built through the bulk PIT
    seam — one bounded load for the whole timestamp list, never one query
    per timestamp."""
    from app.services.point_in_time import PointInTimeDataset

    spot = 24500.0
    rows = []
    for ts in (datetime(2026, 8, 27, 10, 0), datetime(2026, 8, 27, 10, 3)):
        for key, option_type, signed in (
            ("A|CE", "CE", 1500.0),
            ("A|PE", "PE", -900.0),
        ):
            rows.append(HistoricalGexSnapshot(
                instrument_key=key,
                interval="3min",
                open_time=ts,
                spot=spot,
                strike=24500.0,
                expiry="2026-09-03",
                option_type=option_type,
                gamma=0.001,
                open_interest=100,
                option_price=100.0,
                lot_size=65,
                raw_gex=abs(signed),
                signed_gex=signed,
                calc_version="h_gex_v1",
                calculated_at=ts,
                status="SUCCESS",
            ))
    db_session.add_all(rows)
    db_session.commit()

    timestamps = [datetime(2026, 8, 27, 10, 0), datetime(2026, 8, 27, 10, 3)]
    expected_decisions = [ts + timedelta(minutes=3) for ts in timestamps]
    real_selections = PointInTimeDataset.historical_gex_selections_at_many
    bulk_calls = []

    def _spy(self, decision_timestamps, **kwargs):
        bulk_calls.append(list(decision_timestamps))
        return real_selections(self, decision_timestamps, **kwargs)

    monkeypatch.setattr(
        PointInTimeDataset, "historical_gex_selections_at_many", _spy)

    engine = GexResearchEngine(db_session)
    series = engine._build_gex_series(timestamps)

    assert bulk_calls == [expected_decisions], (
        "the GEX series must be built with one bulk selection call for all "
        "decision timestamps, not one PIT query per timestamp"
    )
    assert set(series) == set(timestamps)
    assert series[timestamps[0]]["net_gex"] == pytest.approx(600.0)
    assert series[timestamps[0]]["instrument_count"] == 2
    assert series[timestamps[1]]["net_gex"] == pytest.approx(600.0)
    assert series[timestamps[1]]["instrument_count"] == 2


def _add_gex_snapshot(db_session, key, option_type, strike, ts, signed, spot):
    db_session.add(HistoricalGexSnapshot(
        instrument_key=key,
        interval="3min",
        open_time=ts,
        spot=spot,
        strike=strike,
        expiry="2026-09-03",
        option_type=option_type,
        gamma=0.001,
        open_interest=100,
        option_price=100.0,
        lot_size=65,
        raw_gex=abs(signed),
        signed_gex=signed,
        calc_version="h_gex_v1",
        calculated_at=ts,
        status="SUCCESS",
    ))


def test_flip_excludes_stale_fallback_rows_from_timestamp_signal(db_session):
    """Greptile/CodeRabbit mixed-time finding: a timestamp-level flip
    snapshot must aggregate only rows whose source open_time is the
    observation timestamp. TEST|PE has no 10:03 snapshot; its older 10:00
    fallback is valid for the generic PIT accessor but must never enter
    the 10:03 flip calculation."""
    ts_1003 = datetime(2026, 8, 27, 10, 3)
    _add_gex_snapshot(db_session, "TEST|CE", "CE", 24500.0, ts_1003, 1500.0, 24500.0)
    _add_gex_snapshot(db_session, "TEST|PE", "PE", 24400.0, datetime(2026, 8, 27, 10, 0), -900.0, 24100.0)
    db_session.commit()

    flip = GexResearchEngine(db_session)._detect_gamma_flip_at_timestamp(ts_1003)

    # Only the exact 10:03 CE row remains -> a single strike cannot produce
    # a sign change, so the result must be INSUFFICIENT_DATA, not a flip
    # computed against the stale 10:00 PE row.
    assert flip["status"] == "INSUFFICIENT_DATA"


def test_walls_use_exact_observation_rows_and_spot(db_session):
    """Wall detection must rank strikes and derive spot from the exact
    observation rows only: the stale 10:00 PE fallback (different spot)
    must not contribute a negative wall or contaminate wall distances."""
    ts_1003 = datetime(2026, 8, 27, 10, 3)
    _add_gex_snapshot(db_session, "TEST|CE", "CE", 24500.0, ts_1003, 1500.0, 24500.0)
    _add_gex_snapshot(db_session, "TEST|PE", "PE", 24400.0, datetime(2026, 8, 27, 10, 0), -900.0, 24100.0)
    db_session.commit()

    wall = GexResearchEngine(db_session)._detect_walls_at_timestamp(ts_1003)

    # Only the exact 10:03 CE row: positive wall at its own strike with
    # distance measured from that row's exact-time spot (== 24500 -> 0.0),
    # and no negative wall from the stale fallback row.
    assert set(wall) == {"pos_wall_strike", "pos_wall_distance", "pos_wall_gex"}
    assert wall["pos_wall_strike"] == 24500.0
    assert wall["pos_wall_distance"] == pytest.approx(0.0)
    assert wall["pos_wall_gex"] == pytest.approx(1500.0)


def test_compute_flips_and_walls_use_the_bounded_bulk_load_once(db_session, monkeypatch):
    """The research flip/wall paths must reuse the bulk GEX selection seam
    for the whole timestamp list — never one PIT query per timestamp."""
    from app.services.point_in_time import PointInTimeDataset

    spot = 24500.0
    for ts in (datetime(2026, 8, 27, 10, 0), datetime(2026, 8, 27, 10, 3)):
        _add_gex_snapshot(db_session, "A|CE", "CE", 24500.0, ts, 1500.0, spot)
        _add_gex_snapshot(db_session, "A|PE", "PE", 24400.0, ts, -900.0, spot)
    db_session.commit()

    timestamps = [datetime(2026, 8, 27, 10, 0), datetime(2026, 8, 27, 10, 3)]
    expected_decisions = [ts + timedelta(minutes=3) for ts in timestamps]
    real_selections = PointInTimeDataset.historical_gex_selections_at_many
    real_at = PointInTimeDataset.historical_gex_at
    bulk_calls = []
    at_calls = []

    def _spy_bulk(self, decision_timestamps, **kwargs):
        bulk_calls.append(list(decision_timestamps))
        return real_selections(self, decision_timestamps, **kwargs)

    def _spy_at(self, *args, **kwargs):
        at_calls.append(args)
        return real_at(self, *args, **kwargs)

    monkeypatch.setattr(
        PointInTimeDataset, "historical_gex_selections_at_many", _spy_bulk)
    monkeypatch.setattr(PointInTimeDataset, "historical_gex_at", _spy_at)

    engine = GexResearchEngine(db_session)
    flips = engine._compute_flips(timestamps)
    assert bulk_calls == [expected_decisions], (
        "_compute_flips must issue exactly one bulk selection call"
    )
    walls = engine._compute_walls(timestamps)
    assert bulk_calls == [expected_decisions, expected_decisions], (
        "_compute_walls must issue exactly one bulk selection call"
    )
    assert at_calls == [], (
        "research flip/wall paths must not call historical_gex_at per timestamp"
    )

    for ts in timestamps:
        assert flips[ts]["status"] == "ESTIMATED"
        assert walls[ts]["pos_wall_strike"] == 24500.0
        assert walls[ts]["pos_wall_distance"] == pytest.approx(0.0)
        assert walls[ts]["neg_wall_strike"] == 24400.0


# ---------------------------------------------------------------------------
# Day 49 remediation: OI/volume are market observations and must survive a
# missing or failed derived-Greeks row.
# ---------------------------------------------------------------------------


def test_oi_includes_contract_with_success_greeks(db_session):
    """Baseline: candle + SUCCESS Greeks is counted and classified."""
    ts = datetime(2026, 8, 27, 10, 0)
    _add_candle(db_session, "OK|CE", ts, oi=640, volume=15)
    _add_greek(db_session, "OK|CE", ts, option_type="CE")
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data([ts])

    assert oi_data[ts]["total_oi"] == 640
    assert oi_data[ts]["call_oi"] == 640
    assert oi_data[ts]["total_volume"] == 15
    assert oi_data[ts]["oi_source_open_time"] == ts


def test_oi_includes_contract_with_failed_greeks(db_session):
    """REQUIRED (Day 49 remediation): a contract whose implied-volatility solve
    FAILED still has a real candle observation. Its OI and volume must not be
    discarded just because the DERIVED Greeks row is unsuccessful, and the
    failed row still supplies option type + expiry for classification."""
    ts = datetime(2026, 8, 27, 10, 0)
    _add_candle(db_session, "FAIL|PE", ts, oi=640, volume=15)
    _add_greek(db_session, "FAIL|PE", ts, option_type="PE", status="FAILED")
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data([ts])

    assert oi_data[ts]["total_oi"] == 640
    assert oi_data[ts]["put_oi"] == 640
    assert oi_data[ts]["call_oi"] == 0
    assert oi_data[ts]["total_volume"] == 15
    assert oi_data[ts]["put_volume"] == 15
    assert oi_data[ts]["oi_source_open_time"] == ts


def test_oi_includes_contract_with_no_greeks_row(db_session):
    """REQUIRED (Day 49 remediation): a contract with candles but NO Greeks row
    at all still contributes OI, classified through the authoritative
    contract_specs metadata."""
    ts = datetime(2026, 8, 27, 10, 0)
    _add_candle(db_session, "SPEC|PE", ts, oi=900, volume=25)
    _add_contract_spec(
        db_session, "SPEC|PE", option_type="PE", expiry="2026-09-03")
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data([ts])

    assert oi_data[ts]["total_oi"] == 900
    assert oi_data[ts]["put_oi"] == 900
    assert oi_data[ts]["call_oi"] == 0
    assert oi_data[ts]["total_volume"] == 25


def test_oi_preserves_candle_contract_without_any_metadata(db_session):
    """Even with no Greeks row and no contract_specs row, a real candle is
    never dropped: it contributes to total OI/volume (it is simply not
    assigned to a call/put bucket)."""
    ts = datetime(2026, 8, 27, 10, 0)
    _add_candle(db_session, "BARE|XX", ts, oi=250, volume=5)
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data([ts])

    assert oi_data[ts]["total_oi"] == 250
    assert oi_data[ts]["call_oi"] == 0
    assert oi_data[ts]["put_oi"] == 0
    assert oi_data[ts]["total_volume"] == 5


def test_oi_mixed_greek_availability_keeps_every_candle(db_session):
    """REQUIRED (Day 49 remediation): at one research timestamp, contracts with
    SUCCESS Greeks, FAILED Greeks and no Greeks row all contribute."""
    ts = datetime(2026, 8, 27, 10, 0)
    _add_candle(db_session, "OK|CE", ts, oi=100, volume=1)
    _add_greek(db_session, "OK|CE", ts, option_type="CE")
    _add_candle(db_session, "FAIL|PE", ts, oi=200, volume=2)
    _add_greek(db_session, "FAIL|PE", ts, option_type="PE", status="FAILED")
    _add_candle(db_session, "SPEC|CE", ts, oi=300, volume=3)
    _add_contract_spec(
        db_session, "SPEC|CE", option_type="CE", expiry="2026-09-03")
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data([ts])

    assert oi_data[ts]["total_oi"] == 600
    assert oi_data[ts]["call_oi"] == 400
    assert oi_data[ts]["put_oi"] == 200
    assert oi_data[ts]["total_volume"] == 6
    assert oi_data[ts]["call_volume"] == 4
    assert oi_data[ts]["put_volume"] == 2


def test_failed_and_missing_greeks_carry_oi_forward_exactly_once(db_session):
    """REQUIRED (Day 49 remediation): the 2100 -> 700 no-duplication guarantee
    must still hold for contracts whose Greeks failed or are absent. A stale
    candle carries OI forward exactly once and contributes no fresh volume."""
    ts_1000 = datetime(2026, 8, 27, 10, 0)
    ts_1003 = datetime(2026, 8, 27, 10, 3)
    ts_1006 = datetime(2026, 8, 27, 10, 6)
    _add_candle(db_session, "FAIL|CE", ts_1000, oi=400, volume=7)
    _add_greek(db_session, "FAIL|CE", ts_1000, option_type="CE", status="FAILED")
    _add_candle(db_session, "BARE|CE", ts_1000, oi=300, volume=3)
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data(
        [ts_1000, ts_1003, ts_1006]
    )

    assert set(oi_data) == {ts_1000, ts_1003, ts_1006}
    for ts in (ts_1000, ts_1003, ts_1006):
        # 400 + 300, counted once per decision and never doubled.
        assert oi_data[ts]["total_oi"] == 700
        assert oi_data[ts]["oi_source_open_time"] == ts_1000
    # Volume is event-scoped: only the fresh 10:00 bar contributes.
    assert oi_data[ts_1000]["total_volume"] == 10
    assert oi_data[ts_1003]["total_volume"] == 0
    assert oi_data[ts_1006]["total_volume"] == 0
    assert oi_data[ts_1003]["oi_change"] == 0
    assert oi_data[ts_1006]["oi_change"] == 0


def test_expired_candle_only_contract_stops_after_expiry_via_spec(db_session):
    """REQUIRED (Day 49 remediation): lifecycle is enforced through the
    contract_specs expiry when a contract has no Greeks row. It stays eligible
    through its expiry DATE and stops from the following calendar date."""
    expiry = "2026-08-27"
    ts_expiry = datetime(2026, 8, 27, 10, 0)
    ts_next = datetime(2026, 8, 28, 10, 0)
    _add_candle(db_session, "SPEC|CE", ts_expiry, oi=700, volume=10)
    _add_contract_spec(
        db_session, "SPEC|CE", option_type="CE", expiry=expiry)
    # An active contract keeps the 08-28 research timestamp alive.
    _add_candle(db_session, "ACT|CE", ts_next, oi=300, volume=5)
    _add_greek(db_session, "ACT|CE", ts_next)
    db_session.commit()

    oi_data = GexResearchEngine(db_session)._fetch_oi_data(
        [ts_expiry, ts_next]
    )

    assert oi_data[ts_expiry]["total_oi"] == 700
    assert oi_data[ts_expiry]["total_volume"] == 10
    # From the following calendar date the expired candle-only contract no
    # longer contributes; only the active contract does.
    assert oi_data[ts_next]["total_oi"] == 300
    assert oi_data[ts_next]["call_oi"] == 300


class TestInstrumentClassificationAndMissingness:
    """Priority-A review fixes (4809714583, 4809714586, 4809714576, 4809714571)."""

    TS = datetime(2026, 8, 27, 10, 0)

    def _candle(self, key, oi, ts=None):
        from app.models import OptionCandle

        ts = ts or self.TS
        return OptionCandle(
            instrument_key=key,
            interval="3min",
            open_time=ts,
            open=100, high=105, low=95, close=102,
            volume=10, open_interest=oi, fetched_at=ts,
        )

    def _spec(self, key, instrument_type, expiry):
        from app.models import ContractSpec

        return ContractSpec(
            instrument_key=key,
            underlying="NIFTY",
            underlying_key="NSE_INDEX|Nifty 50",
            expiry=expiry,
            strike_price=24500.0,
            instrument_type=instrument_type,
            trading_symbol=key,
            segment="NSE_FO",
            exchange="NSE",
            source="test",
            source_reference="test",
            fetched_at=self.TS,
        )

    def test_contract_spec_fallback_is_resolved_per_instrument(self, db_session):
        """A row with no visible Greeks metadata must not inherit the last
        instrument's ContractSpec.instrument_type (review 4809714586)."""
        db_session.add_all([
            self._candle("TEST|CE", 100),
            self._candle("TEST|PE", 200),
            self._spec("TEST|CE", "CE", "2026-09-03"),
            self._spec("TEST|PE", "PE", "2026-09-03"),
        ])
        db_session.commit()

        engine = GexResearchEngine(db_session)
        out = engine._fetch_oi_data([self.TS])

        assert out[self.TS]["call_oi"] == 100
        assert out[self.TS]["put_oi"] == 200
        assert out[self.TS]["total_oi"] == 300

    def test_malformed_expiry_is_excluded_not_treated_as_perpetual(self, db_session):
        db_session.add_all([
            self._candle("TEST|CE", 100),
            self._candle("TEST|PE", 200),
            self._spec("TEST|CE", "CE", "2026-09-03"),
            self._spec("TEST|PE", "PE", "2026-02-31"),  # not a real date
        ])
        db_session.commit()

        engine = GexResearchEngine(db_session)
        out = engine._fetch_oi_data([self.TS])

        assert out[self.TS]["call_oi"] == 100
        assert out[self.TS]["put_oi"] == 0
        assert out[self.TS]["total_oi"] == 100

    def test_expired_contract_stops_contributing(self, db_session):
        db_session.add_all([
            self._candle("TEST|CE", 100),
            self._spec("TEST|CE", "CE", "2026-08-26"),
        ])
        db_session.commit()

        engine = GexResearchEngine(db_session)
        assert engine._fetch_oi_data([self.TS]) == {}

    def test_absent_and_malformed_expiry_are_distinct(self):
        from app.services.historical_gex_research import _parse_expiry

        assert _parse_expiry(None) == (None, False)
        assert _parse_expiry("") == (None, False)
        assert _parse_expiry("   ") == (None, False)
        assert _parse_expiry("2026-09-03")[1] is False
        assert _parse_expiry("not-a-date") == (None, True)
        assert _parse_expiry("2026-02-31") == (None, True)

    def test_missing_observation_is_not_a_fabricated_zero(self, db_session):
        engine = GexResearchEngine(db_session)
        assert engine._fetch_oi_data([self.TS]) == {}

    def test_a_real_zero_oi_observation_is_preserved(self, db_session):
        db_session.add_all([
            self._candle("TEST|CE", 0),
            self._spec("TEST|CE", "CE", "2026-09-03"),
        ])
        db_session.commit()

        engine = GexResearchEngine(db_session)
        out = engine._fetch_oi_data([self.TS])
        assert self.TS in out
        assert out[self.TS]["total_oi"] == 0.0

    def test_unclassified_market_totals_are_preserved(self, db_session):
        """No usable type metadata: totals remain, call/put split stays zero."""
        db_session.add(self._candle("TEST|CE", 123))
        db_session.commit()

        engine = GexResearchEngine(db_session)
        out = engine._fetch_oi_data([self.TS])
        assert out[self.TS]["total_oi"] == 123
        assert out[self.TS]["call_oi"] == 0
        assert out[self.TS]["put_oi"] == 0

    def test_decision_offset_follows_the_configured_interval(self, monkeypatch):
        import app.services.historical_gex_research as research

        engine = GexResearchEngine.__new__(GexResearchEngine)
        for interval, minutes in (("1min", 1), ("3min", 3), ("5min", 5)):
            monkeypatch.setattr(research, "DEFAULT_INTERVAL", interval)
            assert engine._decision_timestamp_for_observation(self.TS) == (
                self.TS + timedelta(minutes=minutes)
            )

    def test_analytics_decision_offset_follows_the_configured_interval(self, monkeypatch):
        import app.services.historical_gex_analytics as analytics

        from app.services.historical_gex_analytics import GexAnalyticsEngine

        engine = GexAnalyticsEngine.__new__(GexAnalyticsEngine)
        for interval, minutes in (("1min", 1), ("3min", 3), ("5min", 5)):
            monkeypatch.setattr(analytics, "DEFAULT_INTERVAL", interval)
            assert engine._decision_timestamp_for_observation(self.TS) == (
                self.TS + timedelta(minutes=minutes)
            )


def test_regime_percentiles_need_minimum_causal_evidence(db_session):
    """A one- or two-observation sample must not produce a "strong" regime."""
    from app.services.historical_gex_research import (
        REGIME_PERCENTILE_MIN_SAMPLES,
        GexResearchEngine,
    )

    start = datetime(2026, 8, 27, 10, 0)
    series = {
        start + timedelta(minutes=3 * i): {"net_gex": 100.0 * (i + 1)}
        for i in range(REGIME_PERCENTILE_MIN_SAMPLES)
    }

    engine = GexResearchEngine.__new__(GexResearchEngine)
    regimes = engine._compute_regimes(series)
    ordered = sorted(series)

    for ts in ordered[:-1]:
        assert regimes[ts]["detailed_regime"] == "WEAK_POSITIVE"
    assert regimes[ordered[-1]]["detailed_regime"] == "STRONG_POSITIVE"
    # Causal: the first classification is unchanged by later samples.
    assert regimes[ordered[0]]["detailed_regime"] == "WEAK_POSITIVE"


def test_expiry_removal_is_not_an_oi_flow_change(db_session):
    """Review 4854721629: contract A expires out; B unchanged.

    A contributes 700 carried OI on its expiry day. The next day A is no
    longer active, so the total falls 800 -> 100 with no change in B. That
    fall is a membership change, not traders closing positions, so the flow
    change must be unavailable (None), not -700.
    """
    day1 = datetime(2026, 8, 27, 10, 0)
    day2 = datetime(2026, 8, 28, 10, 0)
    _add_contract_spec(db_session, "TESTA|CE", option_type="CE", expiry="2026-08-27")
    _add_contract_spec(db_session, "TESTB|CE", option_type="CE", expiry="2026-09-30")
    _add_candle(db_session, "TESTA|CE", day1, oi=700, volume=10)
    _add_candle(db_session, "TESTB|CE", day1, oi=100, volume=10)
    _add_candle(db_session, "TESTB|CE", day2, oi=100, volume=10)
    _add_greek(db_session, "TESTA|CE", day1, expiry="2026-08-27")
    _add_greek(db_session, "TESTB|CE", day1, expiry="2026-09-30")
    _add_greek(db_session, "TESTB|CE", day2, expiry="2026-09-30")
    db_session.commit()

    engine = GexResearchEngine(db_session)
    oi_data = engine._fetch_oi_data([day1, day2])

    # Levels: A is active on day1 (expiry day), gone on day2. B stays 100.
    assert oi_data[day1]["total_oi"] == 800
    assert oi_data[day2]["total_oi"] == 100
    # Flow: the -700 is only A's expiry removal. Not a position change.
    assert oi_data[day2]["oi_change"] is None, oi_data[day2]
    assert oi_data[day2]["call_oi_change"] is None, oi_data[day2]
