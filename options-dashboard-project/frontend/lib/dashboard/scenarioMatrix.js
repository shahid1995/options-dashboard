// Pure mapping/formatting for the approved top scenario matrix (ADR-023).
// Presentation only: fixed contract rows/columns, null-safe values, and no
// workbook snapshot numbers. Missing/invalid values become null -> "—".

import { toFiniteNumber, DASH } from "./format";

export const MATRIX_COLUMNS = Object.freeze([
  { key: "vix_down_ce_down", label: "VIX down / CE down" },
  { key: "vix_up_ce_up", label: "VIX up / CE up" },
  { key: "vix_down_pe_up", label: "VIX down / PE up" },
  { key: "vix_up_pe_down", label: "VIX up / PE down" },
  { key: "pe_down_minus_ce_down", label: "PE down \u2212 CE down" },
  { key: "ce_up_minus_pe_up", label: "CE up \u2212 PE up" },
]);

export const MATRIX_ROW_DEFS = Object.freeze([
  { key: "previous", label: "Previous 3-min bar" },
  { key: "reference", label: "Latest 3-min bar" },
]);

export const MATRIX_UNAVAILABLE_MESSAGE = "Scenario matrix unavailable.";

const IST_OFFSET_MS = 330 * 60 * 1000;
const MONTHS = [
  "Jan", "Feb", "Mar", "Apr", "May", "Jun",
  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

function cleanText(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

export function normalizeScenarioCount(value) {
  if (typeof value === "boolean") return null;
  const n = toFiniteNumber(value);
  if (n == null || !Number.isInteger(n)) return null;
  return n;
}

function normalizeUniverse(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const ceStrikes = Array.isArray(raw.ce_strikes)
    ? raw.ce_strikes.map(toFiniteNumber).filter((v) => v != null)
    : [];
  const peStrikes = Array.isArray(raw.pe_strikes)
    ? raw.pe_strikes.map(toFiniteNumber).filter((v) => v != null)
    : [];
  return {
    atmStrike: toFiniteNumber(raw.atm_strike),
    ceStrikes,
    peStrikes,
    referenceSpot: toFiniteNumber(raw.reference_spot),
  };
}

export function buildScenarioMatrixModel(payload) {
  const base = {
    available: false,
    status: "unavailable",
    reason: null,
    message: MATRIX_UNAVAILABLE_MESSAGE,
    symbol: null,
    expiryDate: null,
    interval: "3min",
    asOf: null,
    universe: null,
    columns: MATRIX_COLUMNS.map((column) => ({ ...column })),
    rows: [],
  };

  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return base;
  }

  const rowsByKey = new Map();
  if (Array.isArray(payload.rows)) {
    for (const row of payload.rows) {
      if (row && typeof row === "object" && typeof row.key === "string") {
        rowsByKey.set(row.key, row);
      }
    }
  }

  const statusOk = payload.status === "ok";
  const hasBothRows = MATRIX_ROW_DEFS.every((def) => rowsByKey.has(def.key));
  const available = statusOk && hasBothRows;

  const rows = available
    ? MATRIX_ROW_DEFS.map((def) => {
        const raw = rowsByKey.get(def.key);
        const rawValues =
          raw.values && typeof raw.values === "object" && !Array.isArray(raw.values)
            ? raw.values
            : {};
        const values = {};
        for (const column of MATRIX_COLUMNS) {
          values[column.key] = normalizeScenarioCount(rawValues[column.key]);
        }
        return {
          key: def.key,
          label: def.label,
          asOf: cleanText(raw.as_of),
          values,
        };
      })
    : [];

  return {
    ...base,
    available,
    status: available ? "ok" : "unavailable",
    reason: cleanText(payload.reason),
    message: available
      ? null
      : cleanText(payload.message) || MATRIX_UNAVAILABLE_MESSAGE,
    symbol: cleanText(payload.symbol),
    expiryDate: cleanText(payload.expiry_date),
    interval: cleanText(payload.interval) || "3min",
    asOf: cleanText(payload.as_of),
    universe: available ? normalizeUniverse(payload.universe) : null,
    rows,
  };
}

export function formatMatrixAsOf(value) {
  const text = cleanText(value);
  if (!text) return DASH;
  // Backend timestamps carry an offset. Treat naive values as IST rather than
  // letting the browser/server local timezone shift them.
  const hasZone = /(Z|[+-]\d{2}:?\d{2})$/i.test(text);
  const ms = Date.parse(hasZone ? text : `${text}+05:30`);
  if (!Number.isFinite(ms)) return DASH;
  const d = new Date(ms + IST_OFFSET_MS);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getUTCDate())} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}, ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} IST`;
}
