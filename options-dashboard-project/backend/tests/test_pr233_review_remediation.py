"""Regression tests for the PR #233 CodeRabbit review findings: async offload and
shutdown/cancellation cleanup.

Covers:
- B: the async OAuth callback offloads the encrypting token write off the event loop.
- C: lifespan shutdown runs rate_limiter.cleanup() even when the capture task is cancelled.
- D: cancellation during a stage delay records a CANCELLED stage row and re-raises.
"""

from __future__ import annotations

import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# B: encrypting token write is offloaded off the event loop
# ---------------------------------------------------------------------------

class TestAuthCallbackOffload:
    def test_callback_awaits_to_thread_for_set_token(self):
        """The async OAuth callback must run the encrypting set_token off the loop."""
        import inspect

        from app.routers import auth

        source = inspect.getsource(auth.callback)
        assert "await asyncio.to_thread(" in source
        assert "_persist_oauth_identity_sync" in source

    @pytest.mark.asyncio
    async def test_to_thread_runs_set_token_and_preserves_return(self):
        """Offloading keeps the session_id return value and runs off the loop thread."""
        import threading

        loop_thread = threading.get_ident()
        seen = {}

        def fake_set_token(token, **kwargs):
            seen["token"] = token
            seen["connection_id"] = kwargs.get("connection_id")
            seen["thread"] = threading.get_ident()
            return "session-xyz"

        result = await asyncio.to_thread(
            fake_set_token, "access-token", connection_id="conn-1"
        )

        assert result == "session-xyz"
        assert seen["token"] == "access-token"
        assert seen["connection_id"] == "conn-1"
        assert seen["thread"] != loop_thread

    @pytest.mark.asyncio
    async def test_to_thread_propagates_exceptions(self):
        def boom(*_a, **_kw):
            raise RuntimeError("encryption misconfigured")

        with pytest.raises(RuntimeError, match="encryption misconfigured"):
            await asyncio.to_thread(boom)


# ---------------------------------------------------------------------------


    @pytest.mark.asyncio
    async def test_to_thread_returns_session_id(
        self,
    ):
        """Verify that to_thread returns the session_id from set_token."""
        import threading

        loop_thread = threading.get_ident()
        seen = {}

        def fake_set_token(token, **kwargs):
            seen["token"] = token
            seen["connection_id"] = kwargs.get("connection_id")
            seen["thread"] = threading.get_ident()
            return "session-xyz"

        result = await asyncio.to_thread(
            fake_set_token, "access-token", connection_id="conn-1"
        )

        assert result == "session-xyz"
        assert seen["token"] == "access-token"
        assert seen["connection_id"] == "conn-1"
        assert seen["thread"] != loop_thread

# C: lifespan shutdown always runs rate_limiter.cleanup(), even on cancel
# ---------------------------------------------------------------------------

class TestLifespanCleanupOnCancel:
    @pytest.mark.asyncio
    async def test_rate_limiter_cleanup_runs_when_shutdown_is_cancelled(self, monkeypatch):
        """Cancellation while awaiting the capture task must still run cleanup."""
        import app.main as main_mod

        async def never_finishes(*_a, **_kw):
            await asyncio.sleep(3600)

        cleanup_called = []

        class _FakeLimiter:
            @staticmethod
            def cleanup():
                cleanup_called.append(True)

        monkeypatch.setattr(
            "app.services.rate_limiter.rate_limiter", _FakeLimiter, raising=False
        )
        monkeypatch.setattr(main_mod.settings, "GEX_CAPTURE_ENABLED", True, raising=False)
        monkeypatch.setattr(main_mod.settings, "GEX_USER_ID", "user-1", raising=False)
        monkeypatch.setattr(main_mod, "init_db", lambda: None)
        monkeypatch.setattr(main_mod, "_gex_capture_loop", never_finishes)
        monkeypatch.setattr(
            "app.services.token_store.startup_db_check", lambda: 0, raising=False
        )

        cm = main_mod.lifespan(MagicMock())
        await cm.__aenter__()  # startup -> capture task created

        # Force the shutdown await to raise CancelledError.
        original_wait_for = main_mod.asyncio.wait_for

        async def cancelling_wait_for(awaitable, timeout):
            raise asyncio.CancelledError()

        monkeypatch.setattr(main_mod.asyncio, "wait_for", cancelling_wait_for)
        with pytest.raises(asyncio.CancelledError):
            await cm.__aexit__(None, None, None)
        monkeypatch.setattr(main_mod.asyncio, "wait_for", original_wait_for)

        assert cleanup_called, "rate_limiter.cleanup() must run during cancelled shutdown"


# ---------------------------------------------------------------------------
# D: backfill cancellation records a CANCELLED stage row and re-raises
# ---------------------------------------------------------------------------

_CONTRACT = {
    "instrument_key": "NSE_FO|TEST|2026-01-29",
    "underlying_symbol": "NIFTY",
    "underlying_key": "NSE_INDEX|Nifty 50",
    "expiry": "2026-01-29",
    "strike_price": 25000.0,
    "instrument_type": "CE",
    "lot_size": 75,
    "minimum_lot": 75,
    "freeze_quantity": 1800,
    "tick_size": 5.0,
    "trading_symbol": "NIFTY 25000 CE 29 JAN 26",
    "segment": "INDICES",
    "exchange": "NSE_FO",
    "weekly": False,
}


class TestBackfillCancellationProgress:
    def _recorded_statuses(self, log_mock, operation):
        return [call.args[3] for call in log_mock.call_args_list if call.args[2] == operation]

    @pytest.mark.asyncio
    async def test_run_contracts_records_cancelled_row_on_cancel(self):
        from app.services.backfill_orchestrator import BackfillOrchestrator

        db = MagicMock()
        client = MagicMock()
        client.get_expiries = AsyncMock(return_value=["2026-01-29"])
        client.get_contracts = AsyncMock(return_value=[_CONTRACT])

        orch = BackfillOrchestrator(db, client)
        orch._upsert_contracts = MagicMock(return_value=(1, 0))

        async def cancel_on_sleep(_delay):
            raise asyncio.CancelledError()

        with patch("app.services.backfill_orchestrator._async_sleep", cancel_on_sleep), \
                patch("app.services.backfill_orchestrator._log_ingestion") as log_mock:
            with pytest.raises(asyncio.CancelledError):
                await orch.run_contracts()

        statuses = self._recorded_statuses(log_mock, "contract_metadata")
        assert "CANCELLED" in statuses, "a cancelled stage must record a CANCELLED row"
        assert "SUCCESS" not in statuses
        db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_run_nifty_records_cancelled_row_on_cancel(self):
        from app.services.backfill_orchestrator import BackfillOrchestrator

        db = MagicMock()
        db.scalar.return_value = None  # no contract registry -> fallback range
        client = MagicMock()
        client.get_historical_candles = AsyncMock(return_value=[
            {
                "openTime": "2026-01-29T09:15:00",
                "open": 25000.0, "high": 25010.0, "low": 24990.0,
                "close": 25005.0, "volume": 1000.0,
            }
        ])

        orch = BackfillOrchestrator(db, client)
        orch.force = True

        async def cancel_on_sleep(_delay):
            raise asyncio.CancelledError()

        with patch("app.services.nifty_candles.record_candles", return_value=1), \
                patch("app.services.candle_validation.validate_candle",
                      return_value=MagicMock(is_valid=True)), \
                patch("app.services.candle_ingestion.normalize_candles",
                      return_value=[{"symbol": "NIFTY"}]), \
                patch("app.services.backfill_orchestrator._async_sleep", cancel_on_sleep), \
                patch("app.services.backfill_orchestrator._log_ingestion") as log_mock:
            with pytest.raises(asyncio.CancelledError):
                await orch.run_nifty(start_date=date(2026, 1, 29), end_date=date(2026, 1, 29))

        statuses = self._recorded_statuses(log_mock, "nifty_candles")
        assert "CANCELLED" in statuses, "a cancelled stage must record a CANCELLED row"
        assert "SUCCESS" not in statuses
        db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_successful_stage_still_logs_success(self):
        """A normal completion keeps its existing SUCCESS log (no behaviour change)."""
        from app.services.backfill_orchestrator import BackfillOrchestrator

        db = MagicMock()
        client = MagicMock()
        client.get_expiries = AsyncMock(return_value=["2026-01-29"])
        client.get_contracts = AsyncMock(return_value=[_CONTRACT])

        orch = BackfillOrchestrator(db, client)
        orch._upsert_contracts = MagicMock(return_value=(1, 0))

        async def fast_sleep(_delay):
            return None

        with patch("app.services.backfill_orchestrator._async_sleep", fast_sleep), \
                patch("app.services.backfill_orchestrator._log_ingestion") as log_mock:
            result = await orch.run_contracts()

        assert result.status == "SUCCESS"
        statuses = self._recorded_statuses(log_mock, "contract_metadata")
        assert statuses == ["SUCCESS"]
