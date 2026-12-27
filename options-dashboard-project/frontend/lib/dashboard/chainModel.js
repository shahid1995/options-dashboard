// Pure Dashboard chain model. Normalizes one canonical chain payload into
// display rows, summary metrics, and canonical per-strike / expiry GEX.
// No fetching, no persistence, no formula duplication:
//   - aggregate OI / PCR / max pain reuse lib/analytics.js
//   - GEX reuses lib/calculations/gex.js (INV-015)

import { oiTotals, putCallRatio, maxPainStrike } from "@/lib/analytics";
import { strikeGex, expiryGex } from "@/lib/calculations/gex";
import { toFiniteNumber } from "./format";

const LEG_FIELDS = ["ltp", "oi", "chg_oi", "volume", "iv", "delta", "theta", "gamma", "vega"];

function normalizeLeg(leg) {
  const src = leg && typeof leg === "object" ? leg : {};
  const out = {};
  for (const field of LEG_FIELDS) {
    out[field] = toFiniteNumber(src[field]);
  }
  return out;
}

export function normalizeRow(row, spot) {
  const src = row && typeof row === "object" ? row : {};
  const strike = toFiniteNumber(src.strike);
  const call = normalizeLeg(src.call);
  const put = normalizeLeg(src.put);
  return {
    strike,
    call,
    put,
    gex: strikeGex({ strike, call, put }, spot),
  };
}

function findAtmStrike(rows, spot) {
  if (spot == null || !rows.length) return null;
  let best = null;
  let bestDist = Infinity;
  for (const row of rows) {
    if (row.strike == null) continue;
    const dist = Math.abs(row.strike - spot);
    if (dist < bestDist) {
      bestDist = dist;
      best = row.strike;
    }
  }
  return best;
}

export function buildDashboardModel(data) {
  const payload = data && typeof data === "object" ? data : {};
  const spot = toFiniteNumber(payload.underlying_spot_price);
  const rawChain = Array.isArray(payload.chain) ? payload.chain : [];
  const rows = rawChain
    .filter((row) => row && typeof row === "object")
    .map((row) => normalizeRow(row, spot));

  const hasAnyCallOi = rows.some((row) => row.call.oi != null);
  const hasAnyPutOi = rows.some((row) => row.put.oi != null);
  const hasAnyOi = hasAnyCallOi || hasAnyPutOi;
  const totals = oiTotals(rows);

  return {
    symbol: payload.symbol ?? null,
    expiryDate: payload.expiry_date ?? null,
    spot,
    strikeCount: rows.length,
    atmStrike: findAtmStrike(rows, spot),
    rows,
    summary: {
      totals: {
        callOI: hasAnyCallOi ? totals.callOI : null,
        putOI: hasAnyPutOi ? totals.putOI : null,
      },
      pcr: putCallRatio(rows),
      maxPain: hasAnyOi ? maxPainStrike(rows) : null,
      gex: expiryGex(rows, spot),
    },
  };
}
