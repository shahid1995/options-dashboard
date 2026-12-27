# Scenario Matrix Backend Plan (Increment B)

**Contract:** `DECISIONS.md` ADR-023 (approved contract for Task 0B / Task 9)
**Scope:** Read-only on-demand backend source for the `/dashboard` top
scenario matrix. No persistence, schema, migration, collection, deployment or
new dependencies.

## 1. Deliverables

1. `backend/app/services/scenario_matrix.py` — pure functions:
   - parse/filter current option contracts for one expiry;
   - select universe (ATM nearest reference spot, tie lower; CE ATM + 4
     higher; PE ATM + 4 lower; require five each);
   - convert candles to timestamp → decimal positive close maps;
   - determine latest common timestamp, aligned bars and the two rows;
   - compute the six scenario counts / differences over the approved window;
   - build `ok` / `unavailable` payloads with explicit reasons.
2. `backend/app/services/upstox_client.py` — add current-contract fetch
   (`GET /v2/option/contract`, not the expired endpoint).
3. `backend/app/services/scenario_matrix_service.py` — orchestration:
   - NIFTY only (`NSE_INDEX|Nifty 50`, `NSE_INDEX|India VIX`);
   - current contracts + historical V3 `minutes/3` from `today-7d` to
     `today-1d` + today's V3 intraday, deduplicated (intraday wins);
   - bounded concurrency; caller broker token only; no DB writes;
   - error mapping: auth propagates (401/clear token), entitlement →
     `entitlement_required`, malformed response → `invalid_data`, other
     Upstox failures → `upstream_error`.
4. `backend/app/routers/chains.py` — `GET
   /chains/{symbol}/scenario-matrix?expiry_date=YYYY-MM-DD`:
   - existing `resolve_symbol` (404), `validate_expiry_date` (422),
     `require_token` (401/403);
   - per-session rate limit 6/min via `rate_limiter` rule
     `/chains/scenario-matrix`;
   - returns payload (HTTP 200) or 401 with token clear on Upstox auth error.
5. Tests:
   - `backend/tests/test_scenario_matrix.py` — pure universe, alignment,
     window (prior-session last bar + same-session prior bars), strict/equal
     comparisons, exact AZ/BA subtraction, negatives, insufficient history,
     unavailable payloads; independent fixtures, no workbook constants.
   - `backend/tests/test_scenario_matrix_service.py` — mocked Upstox client:
     fetch merge/dedup, contract instruments passed, entitlement/upstream
     mapping, unsupported symbol makes no calls, auth propagates.
   - `backend/tests/test_scenario_matrix_router.py` — auth 401/403, unknown
     symbol 404, malformed expiry 422, success payload, auth error clears
     token and returns 401, unsupported symbol returns unavailable payload.

## 2. Payload

```json
{
  "status": "ok",
  "reason": null,
  "message": null,
  "symbol": "NIFTY",
  "expiry_date": "2026-12-29",
  "interval": "3min",
  "as_of": "2026-12-24T11:33:00+05:30",
  "universe": {
    "atm_strike": 25350,
    "ce_strikes": [25350, 25400, 25450, 25500, 25550],
    "pe_strikes": [25350, 25300, 25250, 25200, 25150],
    "reference_spot": 25342.85
  },
  "columns": [
    {"key": "vix_down_ce_down", "label": "VIX down / CE down"},
    {"key": "vix_up_ce_up", "label": "VIX up / CE up"},
    {"key": "vix_down_pe_up", "label": "VIX down / PE up"},
    {"key": "vix_up_pe_down", "label": "VIX up / PE down"},
    {"key": "pe_down_minus_ce_down", "label": "PE down − CE down"},
    {"key": "ce_up_minus_pe_up", "label": "CE up − PE up"}
  ],
  "rows": [
    {
      "key": "previous",
      "label": "Previous 3-min bar",
      "as_of": "2026-12-24T11:30:00+05:30",
      "values": {
        "vix_down_ce_down": 13,
        "vix_up_ce_up": 1,
        "vix_down_pe_up": 12,
        "vix_up_pe_down": 1,
        "pe_down_minus_ce_down": -12,
        "ce_up_minus_pe_up": -11
      }
    },
    {
      "key": "reference",
      "label": "Latest 3-min bar",
      "as_of": "2026-12-24T11:33:00+05:30",
      "values": {
        "vix_down_ce_down": 15,
        "vix_up_ce_up": 1,
        "vix_down_pe_up": 13,
        "vix_up_pe_down": 0,
        "pe_down_minus_ce_down": -15,
        "ce_up_minus_pe_up": -12
      }
    }
  ]
}
```

Unavailable payloads keep `symbol`, `expiry_date`, `interval`, `status:
"unavailable"`, `reason`, safe `message`, and `rows: []`, `columns`, `as_of:
null`, `universe: null`. The example counts above illustrate shape only;
tests derive expected values independently from fixtures.

## 3. Verification

```powershell
cd options-dashboard-project/backend
python -m pytest tests/test_scenario_matrix.py tests/test_scenario_matrix_service.py tests/test_scenario_matrix_router.py -q
python -m pytest -q
```

No live Upstox verification is possible without a signed-in broker token;
runtime unavailability is reported explicitly. No deployment.
