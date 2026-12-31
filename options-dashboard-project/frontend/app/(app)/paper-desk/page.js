"use client";
/**
 * Paper Desk (/paper-desk)
 *
 * Manage the simulated paper account after a strategy is submitted. Explicitly
 * simulated — paper execution stays server-authoritative.
 *
 * Four subviews via `?tab=`:
 *   overview   — server-backed capital/equity, open exposure, recent activity
 *   positions  — open/closed positions with the existing exit workflow
 *   orders     — confirmed paper orders with status filters
 *   journal    — backend-backed trade journal
 *
 * Domain logic is NOT reimplemented here: Positions and Orders compose the
 * existing surfaces (which already own the preview/confirm exit flow and the
 * order-detail drawer), and this page reads the existing capital/journal APIs.
 */
import { Suspense, useEffect, useMemo, useState, useCallback } from "react";
import { useSearchParams } from "next/navigation";
import {
  getPaperCapital,
  getPaperPositionsFiltered,
  getPaperOrdersFiltered,
  getPositionsValuation,
  getPaperJournal,
  isAuthError,
} from "@/lib/api";
import { useSessionStatus } from "@/lib/useSessionStatus";
import { C, fmtIN, useIsMobile, SessionExpired } from "@/lib/ui";
import { capitalDisplay } from "@/lib/capital";
import PageHeader from "@/components/app/PageHeader";
import Icon from "@/components/app/NavIcons";
import { LoadingState, EmptyState, ErrorState } from "@/components/app/DataState";
import PositionsView from "@/components/desk/PositionsView";
import OrdersView from "@/components/desk/OrdersView";
import TabBar from "@/components/app/TabBar";

const TABS = [
  { key: "overview", label: "Overview" },
  { key: "positions", label: "Positions" },
  { key: "orders", label: "Orders" },
  { key: "journal", label: "Trading Journal" },
];

const money = (v) => (v == null || !Number.isFinite(v) ? "—" : `₹${fmtIN(v, 2)}`);
const signed = (v) =>
  v == null || !Number.isFinite(v) ? "—" : `${v >= 0 ? "+" : "−"}₹${fmtIN(Math.abs(v), 2)}`;

function fmtWhen(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}

function Tile({ label, value, color, hint }) {
  return (
    <div
      style={{ background: C.surfaceDeep, border: `1px solid ${C.border}`, borderRadius: 10, padding: "10px 12px", minWidth: 0 }}
    >
      <div style={{ fontSize: 10.5, fontWeight: 700, letterSpacing: 0.7, textTransform: "uppercase", color: C.muted }}>
        {label}
      </div>
      <div style={{ fontSize: 19, fontWeight: 800, color: color || C.text, marginTop: 3, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
        {value}
      </div>
      {hint ? <div style={{ fontSize: 11, color: C.faint, marginTop: 3 }}>{hint}</div> : null}
    </div>
  );
}

function OverviewPanel({ isMobile }) {
  const [capital, setCapital] = useState(null);
  const [positions, setPositions] = useState(null);
  const [orders, setOrders] = useState(null);
  const [valuation, setValuation] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [sessionExpired, setSessionExpired] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [cap, pos, ord] = await Promise.all([
        getPaperCapital(),
        getPaperPositionsFiltered({ status: "open", limit: 500 }),
        getPaperOrdersFiltered({ limit: 8 }),
      ]);
      setCapital(cap);
      setPositions(pos);
      setOrders(ord);
      setError(null);
    } catch (e) {
      if (isAuthError(e)) {
        setSessionExpired(true);
        return;
      }
      setError(e.message || "Could not load the paper account");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    let cancelled = false;
    getPositionsValuation()
      .then((data) => { if (!cancelled) setValuation(data); })
      .catch(() => { if (!cancelled) setValuation(null); });
    return () => { cancelled = true; };
  }, []);

  const valuationByPosition = useMemo(() => {
    const values = {};
    for (const item of valuation?.positions || []) {
      values[item.position_id] = item;
    }
    return values;
  }, [valuation]);

  if (sessionExpired) return <SessionExpired />;
  if (loading) return <LoadingState message="Loading paper account…" />;
  if (error) return <ErrorState message={error} onRetry={load} />;

  const cap = capitalDisplay(capital);
  const openPositions = Array.isArray(positions?.positions)
    ? positions.positions
    : Array.isArray(positions)
      ? positions
      : [];
  const orderList = Array.isArray(orders?.orders) ? orders.orders : Array.isArray(orders) ? orders : [];

  const equity = cap.paperAvailableCash.value;
  const used = cap.capitalUsed.value;
  const starting = cap.paperStartingCapital.value;

  return (
    <div style={{ display: "grid", gridTemplateColumns: isMobile ? "1fr" : "minmax(0, 1.5fr) minmax(0, 1fr)", gap: 16, alignItems: "start" }}>
      <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <section style={{ background: C.surface, border: `1px solid ${C.border}`, borderRadius: 12, padding: 16 }}>
          <div style={{ fontSize: 11, fontWeight: 800, letterSpacing: 1, textTransform: "uppercase", color: C.muted, marginBottom: 12 }}>
            Paper account
          </div>
          <div style={{ display: "grid", gridTemplateColumns: isMobile ? "repeat(2, 1fr)" : "repeat(3, 1fr)", gap: 10 }}>
            <Tile label="Available cash" value={money(equity)} color={C.text} hint="Server-reported paper cash" />
            <Tile label="Capital used" value={money(used)} color={C.gold} hint="Open premium outlay" />
            <Tile label="Starting capital" value={money(starting)} color={C.muted} hint="Simulated account baseline" />
          </div>
          <div style={{ marginTop: 12 }}>
            <a href="/portfolio" style={{ fontSize: 12, fontWeight: 700, color: C.gold, textDecoration: "none" }}>
              View performance &amp; equity curve →
            </a>
          </div>
        </section>

        <section style={{ background: C.surface, border: `1px solid ${C.border}`, borderRadius: 12, padding: 16 }}>
          <div style={{ fontSize: 11, fontWeight: 800, letterSpacing: 1, textTransform: "uppercase", color: C.muted, marginBottom: 12 }}>
            Recent confirmed orders
          </div>
          {orderList.length === 0 ? (
            <EmptyState
              icon="desk"
              title="No confirmed paper orders yet"
              message="Submit a strategy from Strategy Lab and its server-confirmed orders will appear here."
            />
          ) : (
            <div style={{ overflowX: "auto" }}>
              <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12.5 }}>
                <thead>
                  <tr style={{ textAlign: "left", color: C.muted, fontSize: 10.5 }}>
                    <th style={{ padding: "6px 8px" }}>When</th>
                    <th style={{ padding: "6px 8px" }}>Instrument</th>
                    <th style={{ padding: "6px 8px" }}>Side</th>
                    <th style={{ padding: "6px 8px" }}>Status</th>
                  </tr>
                </thead>
                <tbody>
                  {orderList.slice(0, 8).map((o, i) => (
                    <tr key={o.id ?? o.order_id ?? i} style={{ borderTop: `1px solid ${C.borderSubtle}` }}>
                      <td style={{ padding: "7px 8px", color: C.muted, whiteSpace: "nowrap" }}>{fmtWhen(o.created_at)}</td>
                      <td style={{ padding: "7px 8px", color: C.text, whiteSpace: "nowrap" }}>
                        {o.symbol} {o.strike} {String(o.option_type || "").toUpperCase()}
                      </td>
                      <td style={{ padding: "7px 8px", color: C.muted }}>{o.action || o.side}</td>
                      <td style={{ padding: "7px 8px", color: C.muted }}>{o.status}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>

      <section style={{ background: C.surface, border: `1px solid ${C.border}`, borderRadius: 12, padding: 16 }}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, marginBottom: 12 }}>
          <div style={{ fontSize: 11, fontWeight: 800, letterSpacing: 1, textTransform: "uppercase", color: C.muted }}>
            Open exposure
          </div>
          <span style={{ fontSize: 12, color: C.muted }}>{openPositions.length} open</span>
        </div>
        {openPositions.length === 0 ? (
          <EmptyState icon="desk" title="No open positions" message="Open paper strategies appear here with their live exposure." />
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {openPositions.slice(0, 6).map((p, i) => (

              <div
                key={p.id ?? p.position_id ?? i}
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 10,
                  padding: "9px 10px",
                  borderRadius: 8,
                  background: C.surfaceDeep,
                  border: `1px solid ${C.borderSubtle}`,
                }}
              >
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontSize: 12.5, fontWeight: 600, color: C.text, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
                    {p.strategy_name || p.strategy_tag || `${p.symbol || ""} ${p.strike || ""}`.trim() || "Position"}
                  </div>
                  <div style={{ fontSize: 11, color: C.faint, marginTop: 2 }}>
                    {p.symbol || "—"} · qty {p.net_quantity ?? "—"}
                  </div>
                </div>
                <div style={{ textAlign: "right", whiteSpace: "nowrap" }}>
                  {(() => {
                    const positionValuation = valuationByPosition[p.id ?? p.position_id];
                    const livePnl = positionValuation?.live_pnl;
                    const priceStatus = positionValuation?.price_status;
                    const hasValue = livePnl != null && Number.isFinite(livePnl);
                    const isAvailable = priceStatus === "available";
                    const isStale = priceStatus === "stale";
                    const label = isAvailable ? "Live P&L" : isStale ? "Stale snapshot P&L" : "P&L unavailable";
                    return (
                      <>
                        <div style={{ fontSize: 12.5, fontWeight: 700, color: !hasValue || priceStatus === "unavailable" ? C.faint : livePnl >= 0 ? C.green : C.red }}>
                          {hasValue && (isAvailable || isStale) ? signed(livePnl) : "Unavailable"}
                        </div>
                        <div style={{ fontSize: 10.5, color: isStale ? C.warning : C.faint }}>{label}</div>
                      </>
                    );
                  })()}
                </div>
              </div>
            ))}
          </div>
        )}
        <div style={{ marginTop: 12 }}>
          <a href="/paper-desk?tab=positions" style={{ fontSize: 12, fontWeight: 700, color: C.gold, textDecoration: "none" }}>
            Open Positions →
          </a>
        </div>
      </section>
    </div>
  );
}

function JournalPanel({ isMobile }) {
  const [journal, setJournal] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [query, setQuery] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await getPaperJournal();
      setJournal(data);
      setError(null);
    } catch (e) {
      if (isAuthError(e)) {
        setSessionExpired(true);
        return;
      }
      setError(e.message || "Could not load the trading journal");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const trades = useMemo(() => {
    const all = Array.isArray(journal?.trades) ? journal.trades : [];
    if (!query.trim()) return all;
    const q = query.trim().toLowerCase();
    return all.filter((t) => {
      const hay = [
        t.strategy_tag,
        t.symbol,
        ...(t.legs || []).map((l) => `${l.symbol} ${l.strike_price} ${l.option_type}`),
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }, [journal, query]);

  if (sessionExpired) return <SessionExpired />;
  if (loading) return <LoadingState message="Loading trading journal…" />;
  if (error) return <ErrorState message={error} onRetry={load} />;

  const stats = journal?.stats || {};

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      <div style={{ display: "grid", gridTemplateColumns: isMobile ? "repeat(2, 1fr)" : "repeat(4, 1fr)", gap: 10 }}>
        <Tile label="Closed trades" value={stats.closed_trades ?? "—"} color={C.text} hint="Server journal" />
        <Tile
          label="Win rate"
          value={stats.closed_trades ? `${(stats.win_rate * 100).toFixed(1)}%` : "—"}
          color={C.green}
          hint="Closed trades only"
        />
        <Tile
          label="Profit factor"
          value={stats.profit_factor != null ? stats.profit_factor.toFixed(2) : "—"}
          color={C.gold}
          hint="Gross profit ÷ gross loss"
        />
        <Tile label="Realized P&L" value={signed(journal?.account?.net_pnl)} color={C.text} hint="Confirmed exits" />
      </div>

      <section style={{ background: C.surface, border: `1px solid ${C.border}`, borderRadius: 12, padding: 16 }}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, marginBottom: 12, flexWrap: "wrap" }}>
          <div style={{ fontSize: 11, fontWeight: 800, letterSpacing: 1, textTransform: "uppercase", color: C.muted }}>
            Journal trades
          </div>
          <input
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Filter by strategy or instrument…"
            aria-label="Filter journal trades"
            style={{
              background: C.surfaceDeep,
              color: C.text,
              border: `1px solid ${C.border}`,
              borderRadius: 8,
              padding: "6px 10px",
              fontSize: 12.5,
              fontFamily: "inherit",
              minWidth: 220,
            }}
          />
        </div>
        {trades.length === 0 ? (
          <EmptyState
            icon="desk"
            title={query ? "No trades match your filter" : "No journal trades yet"}
            message={
              query
                ? "Try a different strategy or instrument."
                : "Trades the server has confirmed and closed appear in the journal."
            }
          />
        ) : (
          <div style={{ overflowX: "auto" }}>
            <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12.5 }}>
              <thead>
                <tr style={{ textAlign: "left", color: C.muted, fontSize: 10.5 }}>
                  <th style={{ padding: "6px 8px" }}>Strategy</th>
                  <th style={{ padding: "6px 8px" }}>Legs</th>
                  <th style={{ padding: "6px 8px" }}>Status</th>
                  <th style={{ padding: "6px 8px" }}>Opened</th>
                  <th style={{ padding: "6px 8px" }}>Closed</th>
                  <th style={{ padding: "6px 8px" }}>Realized P&amp;L</th>
                </tr>
              </thead>
              <tbody>
                {trades.map((t, i) => {
                  const legs = t.legs || [];
                  const closed = t.status === "closed";
                  const realized = legs.reduce((s, l) => s + (l.realized_pnl || 0), 0);
                  return (
                    <tr key={t.id ?? i} style={{ borderTop: `1px solid ${C.borderSubtle}` }}>
                      <td style={{ padding: "7px 8px", color: C.text, whiteSpace: "nowrap" }}>{t.strategy_tag || "Custom"}</td>
                      <td style={{ padding: "7px 8px", color: C.muted }}>
                        {legs.length} leg{legs.length === 1 ? "" : "s"}
                      </td>
                      <td style={{ padding: "7px 8px", color: closed ? C.green : C.gold }}>{t.status || "—"}</td>
                      <td style={{ padding: "7px 8px", color: C.muted, whiteSpace: "nowrap" }}>{fmtWhen(t.created_at || legs[0]?.entry_at)}</td>
                      <td style={{ padding: "7px 8px", color: closed ? C.text : C.faint, whiteSpace: "nowrap" }}>
                        {closed ? fmtWhen(t.closed_at || t.exit_at) : "—"}
                      </td>
                      <td style={{ padding: "7px 8px", color: closed ? (realized >= 0 ? C.green : C.red) : C.faint, whiteSpace: "nowrap", fontVariantNumeric: "tabular-nums" }}>
                        {closed ? signed(realized) : "—"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

function PaperDeskPageInner() {
  const isMobile = useIsMobile();
  const searchParams = useSearchParams();
  const initialTab = searchParams.get("tab") || "overview";
  const [tab, setTab] = useState(TABS.some((t) => t.key === initialTab) ? initialTab : "overview");
  const { loggedIn, sessionExpired, statusError, setStatusError, statusRetry, setStatusRetry } = useSessionStatus();

  // Keep the tab in sync with an external navigation (e.g. legacy redirect).
  useEffect(() => {
    const fromUrl = searchParams.get("tab");
    if (fromUrl && TABS.some((t) => t.key === fromUrl) && fromUrl !== tab) {
      setTab(fromUrl);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams]);

  const changeTab = (next) => {
    setTab(next);
    if (typeof window !== "undefined") {
      const url = new URL(window.location.href);
      url.searchParams.set("tab", next);
      window.history.replaceState({}, "", url);
    }
  };

  if (statusError) {
    return (
      <ErrorState
        title="Could not verify your session"
        message={statusError}
        onRetry={() => {
          setStatusError(null);
          setStatusRetry((value) => value + 1);
        }}
      />
    );
  }
  if (loggedIn === null) return <LoadingState message="Checking your session…" />;
  if (sessionExpired) return <SessionExpired />;
  if (loggedIn === false) {
    return <ErrorState title="You are not signed in" message="Sign in to StrikeNova to open the Paper Desk." />;
  }

  return (
    <div>
      <PageHeader
        eyebrow="Simulated trading"
        title="Paper Desk"
        purpose="Manage your simulated paper account, positions, orders and journal."
        isMobile={isMobile}
        actions={
          <a
            href="/paper"
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 8,
              fontSize: 12.5,
              fontWeight: 700,
              color: "#0B0E14",
              background: C.gold,
              borderRadius: 8,
              padding: "9px 16px",
              textDecoration: "none",
            }}
          >
            <Icon name="plus" size={15} color="#0B0E14" />
            New Strategy
          </a>
        }
      />

      <TabBar label="Paper Desk views" idPrefix="desk" tabs={TABS} active={tab} onChange={changeTab} />

      {tab === "overview" && (
        <div role="tabpanel" id="desk-panel-overview" aria-labelledby="desk-tab-overview">
          <OverviewPanel isMobile={isMobile} />
        </div>
      )}

      {tab === "positions" && (
        <div role="tabpanel" id="desk-panel-positions" aria-labelledby="desk-tab-positions">
          <PositionsView />
        </div>
      )}

      {tab === "orders" && (
        <div role="tabpanel" id="desk-panel-orders" aria-labelledby="desk-tab-orders">
          <OrdersView />
        </div>
      )}

      {tab === "journal" && (
        <div role="tabpanel" id="desk-panel-journal" aria-labelledby="desk-tab-journal">
          <JournalPanel isMobile={isMobile} />
        </div>
      )}
    </div>
  );
}

// Next.js requires useSearchParams() to sit inside a Suspense boundary for the
// static prerender pass. The inner component owns the page; this wrapper only
// provides the boundary.
export default function PaperDeskPage() {
  return (
    <Suspense fallback={<div style={{ padding: 24, color: "#98A1B6", fontSize: 13 }}>Loading paper desk...</div>}>
      <PaperDeskPageInner />
    </Suspense>
  );
}
