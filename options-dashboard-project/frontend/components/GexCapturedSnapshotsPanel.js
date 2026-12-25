"use client";
/**
 * Captured GEX Snapshots Panel — Issue #211
 *
 * Shows stored GEX snapshots that were *captured* at a point in time
 * (POST /gex/snapshots — uploaded chains, analytics-token captures, or
 * broker-OAuth captures).  These are discrete captures, NOT a continuous
 * historical time series and NOT reconstructed historical GEX derived from
 * historical underlying + option candles.
 *
 * Data comes from the authenticated, owner-scoped GET /gex/snapshots
 * endpoint, so a user only ever sees their own snapshots.  Nothing here
 * fabricates values: a snapshot with no net GEX renders "—".
 */
import { useEffect, useMemo, useState } from "react";
import { C, fmtIN } from "@/lib/ui";
import { AppPanel, SectionTitle } from "@/components/app/styles";
import { getGexSnapshots, isAuthError } from "@/lib/api";

export const SNAPSHOT_SYMBOLS = ["NIFTY", "BANKNIFTY"];

export const SOURCE_LABELS = {
  api_upload: "API upload",
  analytics_token: "Analytics token",
  broker_oauth: "Broker OAuth",
};

const STATUS_COLORS = {
  available: C.green,
  partial: C.gold,
  unavailable: C.red,
  invalid: C.red,
};

// A discrete capture older than this is labelled as stale (informational only;
// the capture is still shown — it is a real historical capture).
export const STALE_AFTER_MS = 24 * 60 * 60 * 1000;

export function sourceLabel(source) {
  if (!source) return "Unknown source";
  return SOURCE_LABELS[source] || source;
}

export function fmtGexCompact(v) {
  if (v == null || !Number.isFinite(v)) return "—";
  const abs = Math.abs(v);
  const sign = v >= 0 ? "+" : "−";
  if (abs >= 1e7) return `${sign}₹${(abs / 1e7).toFixed(2)} Cr`;
  if (abs >= 1e5) return `${sign}₹${(abs / 1e5).toFixed(2)} L`;
  return `${sign}₹${abs.toLocaleString("en-IN", { maximumFractionDigits: 0 })}`;
}

export function formatCapturedAt(iso) {
  if (!iso) return "Unknown time";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "Unknown time";
  // Deterministic, locale-independent formatting (IST is the market zone).
  const opts = {
    timeZone: "Asia/Kolkata",
    year: "numeric",
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  };
  try {
    return `${new Intl.DateTimeFormat("en-IN", opts).format(d)} IST`;
  } catch {
    return d.toISOString();
  }
}

export function ageLabel(iso, now = Date.now()) {
  if (!iso) return null;
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return null;
  const ms = Math.max(0, now - t);
  const mins = Math.floor(ms / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  return `${days}d ago`;
}

function Badge({ children, color }) {
  return (
    <span
      style={{
        display: "inline-block",
        fontSize: 9,
        fontWeight: 700,
        letterSpacing: 0.4,
        padding: "2px 6px",
        borderRadius: 4,
        color,
        border: `1px solid ${color}`,
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </span>
  );
}

function StatCard({ label, value, sub }) {
  return (
    <div
      style={{
        background: C.surface2,
        border: `1px solid ${C.border}`,
        borderRadius: 6,
        padding: "8px 10px",
        minWidth: 0,
      }}
    >
      <div style={{ fontSize: 9, fontWeight: 700, color: C.faint, letterSpacing: 0.5 }}>
        {label}
      </div>
      <div
        style={{
          fontSize: 16,
          fontWeight: 800,
          color: C.text,
          marginTop: 2,
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {value}
      </div>
      {sub && <div style={{ fontSize: 10, color: C.faint, marginTop: 1 }}>{sub}</div>}
    </div>
  );
}

/**
 * Compare two expiry labels chronologically.
 *
 * A bare `Array.prototype.sort()` compares strings lexicographically, which
 * puts e.g. "2026-10-01" before "2026-9-5". Parse YYYY-M-D (padded or not)
 * numerically and fall back to a locale compare for non-date labels.
 */
export function compareExpiries(a, b) {
  const sa = String(a ?? "");
  const sb = String(b ?? "");
  const pa = /^(\d{4})-(\d{1,2})-(\d{1,2})/.exec(sa);
  const pb = /^(\d{4})-(\d{1,2})-(\d{1,2})/.exec(sb);
  if (pa && pb) {
    const na = Number(pa[1]) * 10000 + Number(pa[2]) * 100 + Number(pa[3]);
    const nb = Number(pb[1]) * 10000 + Number(pb[2]) * 100 + Number(pb[3]);
    if (na !== nb) return na - nb;
  }
  return sa.localeCompare(sb);
}

/**
 * Pure presentational view — exported for tests.
 * `snapshots` is the array returned by GET /gex/snapshots (oldest-first).
 */
export function SnapshotsView({
  symbol = "NIFTY",
  symbols = SNAPSHOT_SYMBOLS,
  onSymbolChange,
  snapshots = [],
  loading = false,
  error = null,
  authError = false,
  isMobile = false,
  expiryFilter = "ALL",
  onExpiryChange,
  onRefresh,
  now = Date.now(),
}) {
  const list = Array.isArray(snapshots) ? snapshots : [];
  const expiries = useMemo(() => {
    const set = new Set();
    for (const s of list) {
      if (s?.expiry) set.add(s.expiry);
    }
    return Array.from(set).sort(compareExpiries);
  }, [list]);

  const filtered = useMemo(() => {
    if (expiryFilter === "ALL") return list;
    return list.filter((s) => s.expiry === expiryFilter);
  }, [list, expiryFilter]);

  // Oldest-first from the API; the most recent capture is the last element.
  const latest = list.length ? list[list.length - 1] : null;
  const latestTime = latest?.capturedAt
    ? new Date(latest.capturedAt).getTime()
    : null;
  const stale =
    latestTime != null &&
    Number.isFinite(latestTime) &&
    now - latestTime > STALE_AFTER_MS;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      {/* Scope banner: makes the discrete-capture semantics explicit */}
      <div
        style={{
          ...AppPanel,
          padding: "10px 14px",
          borderLeft: `3px solid ${C.gold}`,
        }}
      >
        <div style={{ fontSize: 11, fontWeight: 700, color: C.gold, letterSpacing: 0.4 }}>
          CAPTURED SNAPSHOTS — DISCRETE CAPTURES, NOT A TIME SERIES
        </div>
        <div style={{ fontSize: 11, color: C.muted, marginTop: 4, lineHeight: 1.5 }}>
          Each row is one GEX snapshot saved at a moment in time. These are
          separate from reconstructed Historical GEX (built from historical
          underlying and option candles) and from live GEX. Missing rows are
          not filled with estimates.
        </div>
      </div>

      {/* Controls */}
      <div
        style={{
          display: "flex",
          gap: 8,
          alignItems: "center",
          flexWrap: "wrap",
        }}
      >
        <div style={{ display: "flex", gap: 4, alignItems: "center" }}>
          <span style={{ fontSize: 10, color: C.faint, fontWeight: 700 }}>SYMBOL</span>
          {symbols.map((sym) => (
            <button
              key={sym}
              type="button"
              onClick={() => onSymbolChange && onSymbolChange(sym)}
              aria-pressed={symbol === sym}
              style={{
                fontSize: 11,
                padding: "4px 10px",
                borderRadius: 5,
                border: `1px solid ${symbol === sym ? C.gold : C.border}`,
                background: symbol === sym ? "rgba(201,161,90,0.1)" : "transparent",
                color: symbol === sym ? C.gold : C.muted,
                cursor: "pointer",
                fontWeight: 600,
              }}
            >
              {sym}
            </button>
          ))}
        </div>

        {expiries.length > 1 && (
          <label style={{ display: "flex", gap: 4, alignItems: "center" }}>
            <span style={{ fontSize: 10, color: C.faint, fontWeight: 700 }}>EXPIRY</span>
            <select
              value={expiryFilter}
              onChange={(e) => onExpiryChange && onExpiryChange(e.target.value)}
              aria-label="Filter snapshots by expiry"
              style={{
                fontSize: 11,
                padding: "4px 6px",
                borderRadius: 5,
                border: `1px solid ${C.border}`,
                background: C.surface2,
                color: C.text,
              }}
            >
              <option value="ALL">All expiries</option>
              {expiries.map((exp) => (
                <option key={exp} value={exp}>
                  {exp}
                </option>
              ))}
            </select>
          </label>
        )}

        {onRefresh && (
          <button
            type="button"
            onClick={onRefresh}
            disabled={loading}
            style={{
              fontSize: 11,
              padding: "4px 10px",
              borderRadius: 5,
              border: `1px solid ${C.border}`,
              background: "transparent",
              color: loading ? C.faint : C.muted,
              cursor: loading ? "default" : "pointer",
              fontWeight: 600,
            }}
          >
            {loading ? "Refreshing…" : "Refresh"}
          </button>
        )}
      </div>

      {authError && (
        <div style={{ ...AppPanel, padding: 24, textAlign: "center" }}>
          <div style={{ fontSize: 13, color: C.muted }}>
            Please log in to view your captured GEX snapshots.
          </div>
        </div>
      )}

      {!authError && error && (
        <div style={{ ...AppPanel, padding: 24, textAlign: "center" }}>
          <div style={{ fontSize: 13, color: C.red, marginBottom: 6 }}>
            Unable to load captured snapshots
          </div>
          <div style={{ fontSize: 11, color: C.faint }}>{error}</div>
        </div>
      )}

      {!authError && !error && loading && list.length === 0 && (
        <div style={{ ...AppPanel, padding: 32, textAlign: "center" }}>
          <div style={{ fontSize: 12, color: C.muted }}>Loading captured snapshots…</div>
        </div>
      )}

      {!authError && !error && !loading && list.length === 0 && (
        <div style={{ ...AppPanel, padding: 32, textAlign: "center" }}>
          <div style={{ fontSize: 13, color: C.muted }}>
            No captured GEX snapshots for {symbol}.
          </div>
          <div style={{ fontSize: 11, color: C.faint, marginTop: 6 }}>
            Snapshots appear here only after a GEX capture is saved. This is
            not missing historical data — reconstructed historical GEX lives in
            the Historical GEX tab.
          </div>
        </div>
      )}

      {!authError && !error && list.length > 0 && (
        <>
          {/* Summary */}
          <div
            style={{
              display: "grid",
              gridTemplateColumns: isMobile ? "1fr 1fr" : "repeat(4, 1fr)",
              gap: 8,
            }}
          >
            <StatCard
              label="SNAPSHOTS"
              value={fmtIN(list.length)}
              sub={`shown: ${fmtIN(filtered.length)}`}
            />
            <StatCard
              label="LATEST CAPTURE"
              value={latest ? ageLabel(latest.capturedAt, now) || "—" : "—"}
              sub={latest ? formatCapturedAt(latest.capturedAt) : undefined}
            />
            <StatCard
              label="LATEST NET GEX"
              value={latest ? fmtGexCompact(latest.netGex) : "—"}
              sub={latest?.expiry ? `Expiry ${latest.expiry}` : undefined}
            />
            <StatCard
              label="SOURCE"
              value={latest ? sourceLabel(latest.dataSource) : "—"}
              sub={latest?.availabilityStatus ? `Status: ${latest.availabilityStatus}` : undefined}
            />
          </div>

          {stale && (
            <div
              style={{
                fontSize: 11,
                color: C.gold,
                background: "rgba(201,161,90,0.1)",
                border: `1px solid ${C.gold}`,
                borderRadius: 6,
                padding: "6px 10px",
              }}
            >
              STALE — the most recent capture for {symbol} is older than 24 hours.
              Nothing newer has been captured.
            </div>
          )}

          {filtered.length === 0 && (
            <div style={{ ...AppPanel, padding: 20, textAlign: "center" }}>
              <div style={{ fontSize: 12, color: C.muted }}>
                No snapshots for expiry {expiryFilter}.
              </div>
            </div>
          )}

          {/* Desktop table */}
          {filtered.length > 0 && !isMobile && (
            <div style={{ ...AppPanel, padding: 0, overflowX: "auto" }}>
              <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 11 }}>
                <thead>
                  <tr style={{ color: C.faint, fontSize: 9, letterSpacing: 0.5 }}>
                    <th style={thStyle}>CAPTURED (IST)</th>
                    <th style={thStyle}>EXPIRY</th>
                    <th style={thStyle}>SOURCE</th>
                    <th style={{ ...thStyle, textAlign: "right" }}>SPOT</th>
                    <th style={{ ...thStyle, textAlign: "right" }}>NET GEX</th>
                    <th style={{ ...thStyle, textAlign: "right" }}>CALL GEX</th>
                    <th style={{ ...thStyle, textAlign: "right" }}>PUT GEX</th>
                    <th style={thStyle}>STATUS</th>
                    <th style={thStyle}>STRIKES</th>
                  </tr>
                </thead>
                <tbody>
                  {filtered.map((s, i) => (
                    <tr
                      key={s.id ?? `${s.capturedAt}-${i}`}
                      style={{ borderTop: `1px solid ${C.border}` }}
                    >
                      <td style={tdStyle}>{formatCapturedAt(s.capturedAt)}</td>
                      <td style={tdStyle}>{s.expiry || "—"}</td>
                      <td style={tdStyle}>{sourceLabel(s.dataSource)}</td>
                      <td style={{ ...tdStyle, textAlign: "right" }}>
                        {s.spot != null ? fmtIN(s.spot, 2) : "—"}
                      </td>
                      <td
                        style={{
                          ...tdStyle,
                          textAlign: "right",
                          fontWeight: 700,
                          color:
                            s.netGex == null
                              ? C.muted
                              : s.netGex >= 0
                              ? C.green
                              : C.red,
                        }}
                      >
                        {fmtGexCompact(s.netGex)}
                      </td>
                      <td style={{ ...tdStyle, textAlign: "right" }}>
                        {fmtGexCompact(s.callGex)}
                      </td>
                      <td style={{ ...tdStyle, textAlign: "right" }}>
                        {fmtGexCompact(s.putGex)}
                      </td>
                      <td style={tdStyle}>
                        <Badge color={STATUS_COLORS[s.availabilityStatus] || C.muted}>
                          {s.availabilityStatus || "unknown"}
                        </Badge>
                      </td>
                      <td style={tdStyle}>
                        {fmtIN(s.validStrikeCount)} / {fmtIN(s.totalStrikeCount)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {/* Mobile cards */}
          {filtered.length > 0 && isMobile && (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {filtered.map((s, i) => (
                <div
                  key={s.id ?? `${s.capturedAt}-${i}`}
                  style={{ ...AppPanel, padding: "10px 12px" }}
                >
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: 8,
                      marginBottom: 6,
                    }}
                  >
                    <span style={{ fontSize: 11, color: C.text, fontWeight: 700 }}>
                      {formatCapturedAt(s.capturedAt)}
                    </span>
                    <Badge color={STATUS_COLORS[s.availabilityStatus] || C.muted}>
                      {s.availabilityStatus || "unknown"}
                    </Badge>
                  </div>
                  <div style={{ fontSize: 10, color: C.faint, marginBottom: 6 }}>
                    {s.expiry || "—"} · {sourceLabel(s.dataSource)} · Strikes{" "}
                    {fmtIN(s.validStrikeCount)}/{fmtIN(s.totalStrikeCount)}
                  </div>
                  <div
                    style={{
                      display: "grid",
                      gridTemplateColumns: "repeat(4, 1fr)",
                      gap: 6,
                      fontSize: 11,
                    }}
                  >
                    <div>
                      <div style={{ fontSize: 9, color: C.faint }}>SPOT</div>
                      <div>{s.spot != null ? fmtIN(s.spot, 2) : "—"}</div>
                    </div>
                    <div>
                      <div style={{ fontSize: 9, color: C.faint }}>NET</div>
                      <div
                        style={{
                          color:
                            s.netGex == null
                              ? C.muted
                              : s.netGex >= 0
                              ? C.green
                              : C.red,
                          fontWeight: 700,
                        }}
                      >
                        {fmtGexCompact(s.netGex)}
                      </div>
                    </div>
                    <div>
                      <div style={{ fontSize: 9, color: C.faint }}>CALL</div>
                      <div>{fmtGexCompact(s.callGex)}</div>
                    </div>
                    <div>
                      <div style={{ fontSize: 9, color: C.faint }}>PUT</div>
                      <div>{fmtGexCompact(s.putGex)}</div>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}

const thStyle = {
  textAlign: "left",
  padding: "8px 10px",
  fontWeight: 700,
  whiteSpace: "nowrap",
};
const tdStyle = {
  padding: "8px 10px",
  color: C.muted,
  whiteSpace: "nowrap",
  fontVariantNumeric: "tabular-nums",
};

/**
 * Stateful wrapper: loads owner-scoped snapshots for the selected symbol.
 */
export default function GexCapturedSnapshotsPanel({ isMobile = false }) {
  const [symbol, setSymbol] = useState("NIFTY");
  const [snapshots, setSnapshots] = useState([]);
  const [expiryFilter, setExpiryFilter] = useState("ALL");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [authError, setAuthError] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    setAuthError(false);
    setExpiryFilter("ALL");

    getGexSnapshots(symbol, { limit: 500 })
      .then((data) => {
        if (cancelled) return;
        setSnapshots(Array.isArray(data?.snapshots) ? data.snapshots : []);
      })
      .catch((e) => {
        if (cancelled) return;
        if (isAuthError(e)) {
          setAuthError(true);
          setSnapshots([]);
        } else {
          setError(e?.message || "Request failed");
          setSnapshots([]);
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [symbol, reloadKey]);

  return (
    <SnapshotsView
      symbol={symbol}
      onSymbolChange={setSymbol}
      snapshots={snapshots}
      loading={loading}
      error={error}
      authError={authError}
      isMobile={isMobile}
      expiryFilter={expiryFilter}
      onExpiryChange={setExpiryFilter}
      onRefresh={() => setReloadKey((k) => k + 1)}
    />
  );
}
