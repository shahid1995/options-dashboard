// Display formatting helpers for the Dashboard analytics layer.
// Presentation only: missing/invalid values always render as an em dash and
// never as zero, "NaN", or "undefined".

export const DASH = "—";

export function toFiniteNumber(value) {
  if (typeof value === "string") {
    if (value.trim() === "") return null;
  } else if (typeof value !== "number") {
    return null;
  }
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n : null;
}

export function fmtNum(value, decimals = 0) {
  const n = toFiniteNumber(value);
  if (n == null) return DASH;
  return n.toLocaleString("en-IN", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

export function fmtSigned(value, decimals = 0) {
  const n = toFiniteNumber(value);
  if (n == null) return DASH;
  const sign = n > 0 ? "+" : "";
  return `${sign}${fmtNum(n, decimals)}`;
}

export function fmtDecimal(value, maxDecimals = 6) {
  const n = toFiniteNumber(value);
  if (n == null) return DASH;
  return n.toLocaleString("en-IN", { maximumFractionDigits: maxDecimals });
}

export function fmtRatio(value) {
  const n = toFiniteNumber(value);
  if (n == null) return DASH;
  return n.toFixed(2);
}

export function fmtTime(value) {
  if (value == null) return DASH;
  const d = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(d.getTime())) return DASH;
  return d.toLocaleTimeString("en-IN");
}
