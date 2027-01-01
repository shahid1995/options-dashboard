"""On-demand, user-scoped opening Greek baseline (ADR-024).

Read-only: no database writes, no shared market-data cache, no collector.
The caller's broker token fetches 3-minute candles.  Successfully reconstructed
09:15 values are process-local and keyed by authenticated user, never token.

Concurrency model
-----------------
Opening values depend only on the 09:15 first-candle data, contract identity
and trade date; they do not depend on the caller's live spot.  The cache
therefore stores one entry per (user, trade date, symbol) with per-contract
values, and each request computes its own required universe from that entry.

* Base metadata loading is single-flighted per (cache key, token fingerprint).
  The fingerprint is a SHA-256 digest, so raw broker tokens never appear in
  keys, logs or payloads.  Different tokens never share an in-flight
  authentication operation: one token's auth failure cannot poison another.
* Contract-value extension is serialized per cache entry (and, in practice,
  per event loop).  Concurrent callers with different live spots each compute
  and receive their own target universe; the first fetches missing contracts,
  the next reuses cached values and only fetches contracts it additionally
  needs.  No caller can receive the first caller's smaller target by mistake.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable

from app.services.opening_greeks import (
    IST,
    MAX_UNIVERSE_CONTRACTS,
    SPOT_KEY,
    SUPPORTED_SYMBOL,
    ContractDataError,
    ExpiryPair,
    OptionContract,
    extract_first_candle_open,
    first_candle_ready,
    live_atm,
    opening_contract_greek,
    opening_atm,
    parse_option_contracts,
    select_opening_universe,
    static_opening_universe,
)
from app.services.upstox_client import (
    UpstoxAuthenticationError,
    UpstoxBudgetExhaustedError,
    UpstoxClient,
    UpstoxClientError,
    UpstoxEntitlementError,
    UpstoxResponseError,
)
from app.services.upstream_budget import BudgetRule, UpstreamRequestBudget

OPENING_BUDGET_RULES = {
    # Together with the matrix rules these ceilings remain below the documented
    # per-user broker limits (50/sec, 500/min, 2,000/30min).
    "option_contracts": BudgetRule(per_second=4, per_minute=20, per_half_hour=100),
    "intraday_candles": BudgetRule(per_second=12, per_minute=180, per_half_hour=900),
}
opening_upstream_budget = UpstreamRequestBudget(rules=OPENING_BUDGET_RULES)

FETCH_CONCURRENCY = 8
CACHE_MAX_ENTRIES = 128
CACHE_MAX_VALUES = 640
NEGATIVE_CACHE_SECONDS = 10.0
# Opening values are immutable for the trade date.  The TTL is a safety valve
# so a long-lived process cannot retain an entry indefinitely; cross-day
# freshness is enforced by the trade-date cache key and explicit expiry check.
CACHE_TTL_SECONDS = 6 * 60 * 60


class _StaticTokenProvider:
    def __init__(self, token: str):
        self._token = token

    def get_token(self) -> str | None:
        return self._token


def _default_client_factory(token: str) -> UpstoxClient:
    return UpstoxClient(
        token_provider=_StaticTokenProvider(token),
        request_budget=opening_upstream_budget,
        async_sleep_fn=asyncio.sleep,
    )


def _ist_now() -> datetime:
    return datetime.now(IST)


@dataclass
class _OpenValue:
    delta: float
    theta: float
    vega: float


@dataclass
class _Entry:
    pair: ExpiryPair
    spot_open: float
    atm: float
    contracts: dict[date, list[OptionContract]]
    created_at: datetime
    values: dict[str, _OpenValue] = field(default_factory=dict)
    failures: dict[str, tuple[str, float]] = field(default_factory=dict)


@dataclass(frozen=True)
class _CacheKey:
    user_id: str
    trade_date: date
    symbol: str


@dataclass(frozen=True)
class _BaseInflightKey:
    """Inflight base-load key; contains a token fingerprint, never the token."""

    user_id: str
    trade_date: date
    symbol: str
    token_fingerprint: str


def _token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class _BaseUnavailable(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _message(reason: str) -> str:
    return {
        "unsupported_symbol": "Opening-to-live Greeks currently supports NIFTY only.",
        "opening_not_ready": "The 09:15 first 3-minute candle is not complete yet.",
        "opening_spot_unavailable": "The NIFTY 09:15 opening candle open is unavailable.",
        "opening_universe_too_large": "The required opening universe exceeds the request bound.",
        "expiry_pair_unavailable": "The current and next NIFTY expiries could not be resolved.",
        "opening_contracts_unavailable": "One or more required 09:15 opening inputs are unavailable.",
        "upstream_budget_exhausted": "The market-data request budget is exhausted. Try again later.",
        "entitlement_required": "The connected broker plan does not provide the required data.",
        "upstream_error": "The broker opening data could not be fetched.",
        "invalid_data": "The broker returned invalid opening data.",
        "opening_input_unavailable": "One or more required 09:15 opening inputs are unavailable.",
    }.get(reason, "Opening data is unavailable.")


def _empty_payload(symbol: str, trade_date: date, reason: str) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "reason": reason,
        "message": _message(reason),
        "symbol": symbol,
        "trade_date": trade_date.isoformat(),
        "pair": None,
        "opening": None,
        "contracts": [],
        "failures": [],
        "omitted_contract_count": 0,
        "generated_at": _ist_now().isoformat(),
    }


def _validate_live_spot(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ContractDataError("live_spot must be a positive finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ContractDataError("live_spot must be a positive finite number") from exc
    if not math.isfinite(number) or number <= 0:
        raise ContractDataError("live_spot must be a positive finite number")
    return number


class OpeningGreeksService:
    def __init__(
        self,
        client_factory: Callable[[str], Any] | None = None,
        now: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
    ):
        self._client_factory = client_factory or _default_client_factory
        self._now = now or _ist_now
        self._monotonic = monotonic or time.monotonic
        self._cache: "OrderedDict[_CacheKey, _Entry]" = OrderedDict()
        self._base_inflight: dict[_BaseInflightKey, asyncio.Task] = {}
        # Entry locks are scoped to the running event loop so a cached entry can
        # safely be reused by sequential asyncio.run() calls in tests.
        self._entry_locks: dict[tuple[_CacheKey, int], asyncio.Lock] = {}

    async def get_opening(
        self,
        *,
        user_id: str,
        token: str,
        symbol: str,
        live_spot: float | None = None,
    ) -> dict[str, Any]:
        symbol = symbol.upper()
        now = self._now().astimezone(IST)
        trade_date = now.date()
        if symbol != SUPPORTED_SYMBOL:
            return _empty_payload(symbol, trade_date, "unsupported_symbol")
        if not first_candle_ready(now, trade_date):
            return _empty_payload(symbol, trade_date, "opening_not_ready")
        validated_live_spot = _validate_live_spot(live_spot)

        key = _CacheKey(user_id, trade_date, symbol)
        try:
            entry, base_client = await self._get_or_load_base(key, token, now)
        except _BaseUnavailable as exc:
            return _empty_payload(symbol, trade_date, exc.reason)

        lock = self._entry_lock(key)
        async with lock:
            # The cache may have been replaced while we waited for the lock;
            # always use the current entry for this user/date/symbol.
            entry = self._get_valid_entry(key, now) or entry
            static = static_opening_universe(entry.contracts, entry.pair, entry.atm)
            live_atm_value = (
                live_atm(validated_live_spot)
                if validated_live_spot is not None
                else None
            )
            union = select_opening_universe(
                entry.contracts, entry.pair, entry.atm, live_atm_value
            )
            omitted = 0
            target = union
            if len(union) > MAX_UNIVERSE_CONTRACTS:
                target = static
                omitted = len(union) - len(target)

            reason = "opening_universe_too_large" if omitted else None
            if target:
                fetch_reason = await self._ensure_values(
                    entry,
                    token,
                    target,
                    key.trade_date,
                    client=base_client,
                )
                if fetch_reason is not None:
                    reason = fetch_reason

            return self._payload(
                key, entry, target, omitted=omitted, override_reason=reason
            )

    # ------------------------------------------------------------------
    # Base metadata cache / single-flight
    # ------------------------------------------------------------------

    def _entry_lock(self, key: _CacheKey) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock_key = (key, id(loop))
        lock = self._entry_locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            self._entry_locks[lock_key] = lock
        return lock

    async def _get_or_load_base(
        self,
        key: _CacheKey,
        token: str,
        now: datetime,
    ) -> tuple[_Entry, Any | None]:
        entry = self._get_valid_entry(key, now)
        if entry is not None:
            return entry, None

        inflight_key = _BaseInflightKey(
            user_id=key.user_id,
            trade_date=key.trade_date,
            symbol=key.symbol,
            token_fingerprint=_token_fingerprint(token),
        )
        task = self._base_inflight.get(inflight_key)
        if task is None or task.done():
            task = asyncio.create_task(
                self._load_base(key, token, now),
                name="opening-greeks-base",
            )
            self._base_inflight[inflight_key] = task
            task.add_done_callback(
                lambda done, ikey=inflight_key: self._finish_base(ikey, done)
            )
        return await asyncio.shield(task)

    def _finish_base(self, inflight_key: _BaseInflightKey, task: asyncio.Task) -> None:
        if self._base_inflight.get(inflight_key) is task:
            self._base_inflight.pop(inflight_key, None)
        if not task.cancelled():
            task.exception()  # mark retrieved when no caller is left

    def _get_valid_entry(self, key: _CacheKey, now: datetime) -> _Entry | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        age = (now - entry.created_at).total_seconds()
        if age > CACHE_TTL_SECONDS or age < 0:
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return entry

    def _put_entry(self, key: _CacheKey, entry: _Entry, now: datetime) -> None:
        # Trade-date keys make old entries unusable.  Evict expired first, then
        # least-recently-used entries; eviction never crosses user ownership.
        for old_key in list(self._cache):
            old_entry = self._cache[old_key]
            age = (now - old_entry.created_at).total_seconds()
            if (
                old_key is not key
                and (
                    old_key.trade_date != key.trade_date
                    or age > CACHE_TTL_SECONDS
                    or age < 0
                )
            ):
                self._cache.pop(old_key, None)
        self._cache[key] = entry
        self._cache.move_to_end(key)
        while len(self._cache) > CACHE_MAX_ENTRIES:
            self._cache.popitem(last=False)

    async def _load_base(
        self,
        key: _CacheKey,
        token: str,
        now: datetime,
    ) -> tuple[_Entry, Any]:
        client = self._client_factory(token)
        try:
            raw_contracts = await client.get_option_contracts(SPOT_KEY)
            grouped, pair, contract_error = parse_option_contracts(
                raw_contracts, key.trade_date
            )
            if contract_error or pair is None:
                raise _BaseUnavailable(contract_error or "expiry_pair_unavailable")
            candles = await client.get_intraday_candles(
                SPOT_KEY, unit="minutes", interval=3
            )
            spot_open, _ = extract_first_candle_open(candles, key.trade_date)
            if spot_open is None:
                raise _BaseUnavailable("opening_spot_unavailable")
            pair_groups = {
                expiry: list(grouped.get(expiry, ()))
                for expiry in (pair.current, pair.next)
            }
            entry = _Entry(
                pair=pair,
                spot_open=spot_open,
                atm=opening_atm(spot_open),
                contracts=pair_groups,
                created_at=now,
            )
            static = static_opening_universe(pair_groups, pair, entry.atm)
            if len(static) > MAX_UNIVERSE_CONTRACTS:
                raise _BaseUnavailable("opening_universe_too_large")
        except UpstoxAuthenticationError:
            raise
        except _BaseUnavailable:
            raise
        except UpstoxEntitlementError as exc:
            raise _BaseUnavailable("entitlement_required") from exc
        except UpstoxBudgetExhaustedError as exc:
            raise _BaseUnavailable("upstream_budget_exhausted") from exc
        except UpstoxResponseError as exc:
            raise _BaseUnavailable("invalid_data") from exc
        except UpstoxClientError as exc:
            raise _BaseUnavailable("upstream_error") from exc

        # Another token's base load may have completed while this one fetched.
        # Reuse the canonical entry for the cache key so concurrent callers
        # converge on one shared, user-scoped value store.
        existing = self._get_valid_entry(key, now)
        if existing is not None:
            return existing, client
        self._put_entry(key, entry, now)
        return entry, client

    # ------------------------------------------------------------------
    # Contract value loading
    # ------------------------------------------------------------------

    async def _ensure_values(
        self,
        entry: _Entry,
        token: str,
        target: list[OptionContract],
        trade_date: date,
        *,
        client: Any | None = None,
    ) -> str | None:
        clock = self._monotonic()
        to_fetch: list[OptionContract] = []
        for contract in target:
            if contract.key in entry.values:
                continue
            failure = entry.failures.get(contract.key)
            if failure and clock - failure[1] < NEGATIVE_CACHE_SECONDS:
                # Fresh negative-cache entry: do not hammer the broker again.
                continue
            entry.failures.pop(contract.key, None)
            to_fetch.append(contract)

        if not to_fetch:
            return None

        request_client = client if client is not None else self._client_factory(token)
        try:
            await self._fetch_values(request_client, entry, to_fetch, trade_date)
        except UpstoxAuthenticationError:
            raise
        except UpstoxEntitlementError:
            return "entitlement_required"
        except UpstoxBudgetExhaustedError:
            return "upstream_budget_exhausted"
        except UpstoxResponseError:
            return "invalid_data"
        except UpstoxClientError:
            return "upstream_error"
        return None

    async def _fetch_values(
        self,
        client: Any,
        entry: _Entry,
        contracts: list[OptionContract],
        trade_date: date,
    ) -> None:
        semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)

        async def one(contract: OptionContract) -> None:
            async with semaphore:
                try:
                    candles = await client.get_intraday_candles(
                        contract.instrument_key, unit="minutes", interval=3
                    )
                    option_open, candle_error = extract_first_candle_open(
                        candles, trade_date
                    )
                    if option_open is None:
                        entry.failures[contract.key] = (
                            candle_error or "opening_candle_missing",
                            self._monotonic(),
                        )
                        return
                    value, greek_error = opening_contract_greek(
                        contract,
                        spot_open=entry.spot_open,
                        trade_date=trade_date,
                        option_open=option_open,
                    )
                    if value is None:
                        entry.failures[contract.key] = (
                            greek_error or "opening_greeks_unavailable",
                            self._monotonic(),
                        )
                        return
                    if (
                        contract.key not in entry.values
                        and len(entry.values) >= CACHE_MAX_VALUES
                    ):
                        entry.failures[contract.key] = (
                            "opening_cache_capacity",
                            self._monotonic(),
                        )
                        return
                    entry.values[contract.key] = _OpenValue(**value)
                    entry.failures.pop(contract.key, None)
                except UpstoxAuthenticationError:
                    raise
                except UpstoxEntitlementError:
                    raise
                except UpstoxBudgetExhaustedError:
                    entry.failures[contract.key] = (
                        "upstream_budget_exhausted",
                        self._monotonic(),
                    )
                except UpstoxResponseError:
                    entry.failures[contract.key] = (
                        "invalid_upstream_data",
                        self._monotonic(),
                    )
                except UpstoxClientError:
                    entry.failures[contract.key] = (
                        "upstream_error",
                        self._monotonic(),
                    )

        tasks = [asyncio.create_task(one(contract)) for contract in contracts]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    def _payload(
        self,
        key: _CacheKey,
        entry: _Entry,
        target: list[OptionContract],
        *,
        omitted: int,
        override_reason: str | None,
    ) -> dict[str, Any]:
        contracts_payload: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        missing = 0
        for contract in target:
            value = entry.values.get(contract.key)
            if value is not None:
                contracts_payload.append(
                    {
                        "expiry": contract.expiry.isoformat(),
                        "strike": contract.strike,
                        "side": contract.side,
                        "status": "available",
                        "reason": None,
                        "delta": value.delta,
                        "theta": value.theta,
                        "vega": value.vega,
                    }
                )
                continue
            missing += 1
            failure = entry.failures.get(contract.key)
            contract_reason = failure[0] if failure else "opening_input_unavailable"
            failures.append(
                {
                    "expiry": contract.expiry.isoformat(),
                    "strike": contract.strike,
                    "side": contract.side,
                    "reason": contract_reason,
                }
            )
            contracts_payload.append(
                {
                    "expiry": contract.expiry.isoformat(),
                    "strike": contract.strike,
                    "side": contract.side,
                    "status": "unavailable",
                    "reason": contract_reason,
                    "delta": None,
                    "theta": None,
                    "vega": None,
                }
            )

        complete = missing == 0 and omitted == 0 and override_reason is None
        top_reason = override_reason
        if not complete and top_reason is None:
            top_reason = "opening_universe_too_large" if omitted else None
            if top_reason is None and failures:
                failure_reasons = {failure["reason"] for failure in failures}
                # Surface a uniform upstream failure reason so the client can
                # apply its bounded retry policy; mixed/missing-candle failures
                # stay an explicit incomplete opening baseline.
                if failure_reasons <= {
                    "upstream_budget_exhausted",
                    "upstream_error",
                    "invalid_upstream_data",
                }:
                    top_reason = next(iter(failure_reasons))
                    if top_reason == "invalid_upstream_data":
                        top_reason = "invalid_data"
            if top_reason is None:
                top_reason = "opening_contracts_unavailable"
        return {
            "status": "complete" if complete else "incomplete",
            "reason": top_reason,
            "message": _message(top_reason) if top_reason else None,
            "symbol": key.symbol,
            "trade_date": key.trade_date.isoformat(),
            "pair": {
                "current_expiry": entry.pair.current.isoformat(),
                "next_expiry": entry.pair.next.isoformat(),
            },
            "opening": {
                "as_of": datetime.combine(
                    key.trade_date,
                    datetime.min.time().replace(hour=9, minute=15),
                    tzinfo=IST,
                ).isoformat(),
                "spot": entry.spot_open,
                "atm": entry.atm,
                "price_source": "first_3m_candle_open",
                "greeks_source": "striknova_bs_model",
                "units": {
                    "delta": "per_underlying_point",
                    "theta": "per_calendar_day",
                    "vega": "per_volatility_point",
                },
                "lot_multiplier": 1,
            },
            "contracts": contracts_payload,
            "failures": failures,
            "omitted_contract_count": omitted,
            "generated_at": self._now().astimezone(IST).isoformat(),
        }
