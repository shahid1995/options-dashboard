"""On-demand scenario-matrix source using the caller's Upstox token (ADR-023).

Read-only: fetches current contracts + V3 3-minute candles, computes the
matrix with :mod:`app.services.scenario_matrix`, and persists nothing.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Any, Callable

from app.services.scenario_matrix import (
    IST,
    MATRIX_INTERVAL,
    MATRIX_LOOKBACK_DAYS,
    MATRIX_UNIT,
    SUPPORTED_SYMBOLS,
    compute_matrix,
    latest_common_timestamp,
    merge_series,
    parse_contracts,
    select_universe,
    unavailable_payload,
)
from app.services.upstox_client import (
    UpstoxAuthenticationError,
    UpstoxBudgetExhaustedError,
    UpstoxClient,
    UpstoxClientError,
    UpstoxEntitlementError,
    UpstoxResponseError,
)
from app.services.upstream_budget import (
    UpstreamRequestBudget,
    matrix_upstream_budget,
)

CONTRACT_FETCH_CONCURRENCY = 4


class _StaticTokenProvider:
    def __init__(self, token: str):
        self._token = token

    def get_token(self) -> str | None:
        return self._token


def _default_client_factory(
    token: str,
    request_budget: UpstreamRequestBudget | None = None,
) -> UpstoxClient:
    return UpstoxClient(
        token_provider=_StaticTokenProvider(token),
        request_budget=request_budget or matrix_upstream_budget,
        # The matrix route is async; retry delays must suspend only this
        # coroutine instead of blocking the worker event loop.
        async_sleep_fn=asyncio.sleep,
    )


def _ist_now() -> datetime:
    return datetime.now(IST)


class ScenarioMatrixService:
    def __init__(
        self,
        client_factory: Callable[[str], Any] | None = None,
        now: Callable[[], datetime] | None = None,
        request_budget: UpstreamRequestBudget | None = None,
    ):
        self._request_budget = request_budget or matrix_upstream_budget
        self._client_factory = client_factory or (
            lambda token: _default_client_factory(token, self._request_budget)
        )
        self._now = now or _ist_now

    async def get_matrix(
        self,
        token: str,
        symbol: str,
        expiry_date: str,
    ) -> dict[str, Any]:
        config = SUPPORTED_SYMBOLS.get(symbol.upper())
        if not config:
            return unavailable_payload(symbol.upper(), expiry_date, "unsupported_symbol")

        today: date = self._now().astimezone(IST).date()
        from_date = today - timedelta(days=MATRIX_LOOKBACK_DAYS)
        to_date = today - timedelta(days=1)

        client = self._client_factory(token)
        try:
            contracts = await client.get_option_contracts(config["spot_key"])
            base_series = await self._fetch_many(
                client, [config["vix_key"], config["spot_key"]], from_date, to_date
            )
            vix_series = base_series.get(config["vix_key"], {})
            spot_series = base_series.get(config["spot_key"], {})
            anchor_ts = latest_common_timestamp(vix_series, spot_series)
            if anchor_ts is None:
                return unavailable_payload(symbol.upper(), expiry_date, "no_data")

            ce_contracts, pe_contracts = parse_contracts(contracts, expiry_date)
            if not ce_contracts and not pe_contracts:
                return unavailable_payload(symbol.upper(), expiry_date, "no_data")

            universe = select_universe(
                ce_contracts, pe_contracts, spot_series[anchor_ts]
            )
            if universe is None:
                return unavailable_payload(
                    symbol.upper(), expiry_date, "insufficient_strikes"
                )

            option_keys = list(dict.fromkeys([*universe.ce_keys, *universe.pe_keys]))
            option_series = await self._fetch_many(
                client, option_keys, from_date, to_date
            )
            series_by_key = {
                config["vix_key"]: vix_series,
                config["spot_key"]: spot_series,
                **option_series,
            }
            return compute_matrix(symbol.upper(), expiry_date, series_by_key, universe)
        except UpstoxAuthenticationError:
            raise
        except UpstoxEntitlementError:
            return unavailable_payload(
                symbol.upper(), expiry_date, "entitlement_required"
            )
        except UpstoxBudgetExhaustedError:
            return unavailable_payload(
                symbol.upper(), expiry_date, "upstream_budget_exhausted"
            )
        except UpstoxResponseError:
            return unavailable_payload(symbol.upper(), expiry_date, "invalid_data")
        except UpstoxClientError:
            return unavailable_payload(symbol.upper(), expiry_date, "upstream_error")

    async def _fetch_many(
        self,
        client: Any,
        keys: list[str],
        from_date: date,
        to_date: date,
    ) -> dict[str, dict]:
        semaphore = asyncio.Semaphore(CONTRACT_FETCH_CONCURRENCY)

        async def fetch_one(key: str) -> tuple[str, dict]:
            async with semaphore:
                return key, await self._fetch_series(client, key, from_date, to_date)

        tasks = [asyncio.create_task(fetch_one(key)) for key in keys]
        try:
            pairs = await asyncio.gather(*tasks)
        except BaseException:
            # A sibling failure or parent cancellation must stop every
            # outstanding fetch.  Gather alone does not cancel siblings, so
            # cancel explicitly, drain them, then re-raise the original error
            # (including asyncio.CancelledError) unchanged.
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return dict(pairs)

    async def _fetch_series(
        self,
        client: Any,
        instrument_key: str,
        from_date: date,
        to_date: date,
    ) -> dict:
        historical = await client.get_historical_candles(
            instrument_key,
            to_date.isoformat(),
            from_date=from_date.isoformat(),
            unit=MATRIX_UNIT,
            interval=MATRIX_INTERVAL,
        )
        intraday = await client.get_intraday_candles(
            instrument_key,
            unit=MATRIX_UNIT,
            interval=MATRIX_INTERVAL,
        )
        return merge_series(historical, intraday)
