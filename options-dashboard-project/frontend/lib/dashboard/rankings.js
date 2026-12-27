// Pure ranking helpers for the Dashboard analytics layer.
// Numeric strength only in v1: no WTT/WTB/RSt/SSt labels.

import { toFiniteNumber } from "./format";

export function totalKnown(values) {
  if (!Array.isArray(values)) return null;
  let sum = 0;
  let known = 0;
  for (const v of values) {
    const n = toFiniteNumber(v);
    if (n == null) continue;
    sum += n;
    known++;
  }
  return known ? sum : null;
}

export function topBy(rows, metric, side, limit = 5) {
  if (!Array.isArray(rows)) return { items: [], total: null };
  const candidates = [];
  for (const row of rows) {
    if (!row || typeof row !== "object") continue;
    const leg = row[side];
    if (!leg || typeof leg !== "object") continue;
    const value = toFiniteNumber(leg[metric]);
    if (value == null) continue;
    const strike = toFiniteNumber(row.strike);
    candidates.push({ strike, value });
  }
  candidates.sort((a, b) => {
    if (b.value !== a.value) return b.value - a.value;
    const as = a.strike == null ? Infinity : a.strike;
    const bs = b.strike == null ? Infinity : b.strike;
    return as - bs;
  });
  const items = candidates.slice(0, Math.max(0, limit));
  return {
    items,
    total: totalKnown(items.map((item) => item.value)),
  };
}

// Magnitude of a value relative to the top value, clamped to [-1, 1].
// Returns null when either input is unavailable or the top value is not
// positive. Numeric context only — not a buy/sell signal or label.
export function strength(value, topValue) {
  const v = toFiniteNumber(value);
  const top = toFiniteNumber(topValue);
  if (v == null || top == null || top <= 0) return null;
  return Math.max(-1, Math.min(1, v / top));
}
