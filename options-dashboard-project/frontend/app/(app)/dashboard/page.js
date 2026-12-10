"use client";
import "./dashboard.css";
import { useEffect, useMemo, useRef, useState } from "react";
import { getStatus, getExpiries, isAuthError } from "@/lib/api";
import { useChainFeed } from "@/lib/useChainFeed";
import { putCallRatio, maxPainStrike, maxOI, oiTotals } from "@/lib/analytics";
import { makeAlert, evaluateAlerts, describeAlert } from "@/lib/alerts";
import { C, TopNav, SymbolTabs, Centered, SessionExpired, fmtIN, fmtChg, useIsMobile } from "@/lib/ui";
import { COLOR } from "@/components/public/tokens";
import { useRouter } from "next/navigation";
import { loadJSON, saveJSON } from "@/lib/storage";
import { useGexCapture } from "@/lib/useGexCapture";
import GexProfileChart from "@/components/GexProfileChart";
// Day 44: shared data-state classification (loading/current/stale/empty/auth-failure).
import { chainState } from "@/lib/chainState";

const WATCHLIST_KEY = "options_dashboard_watchlist_v1";
const ALERTS_KEY = "options_dashboard_alerts_v1";

/* Presentation helpers — formatting only, never new analytics. */
function fmtDecimal(value, decimals = 2) {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return n.toFixed(decimals);
}

function formatExpiry(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
}

function chgClass(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "sn-num";
  return n > 0 ? "sn-num sn-chg-up" : "sn-num sn-chg-down";
}

export default function Dashboard() {
  const [loggedIn, setLoggedIn] = useState(null);
  const [symbol, setSymbol] = useState("NIFTY");
  const [expiries, setExpiries] = useState([]);
  const [expiry, setExpiry] = useState(null);
  const [watchlist, setWatchlist] = useState([]);
  const [alerts, setAlerts] = useState([]);
  const [firedToasts, setFiredToasts] = useState([]);
  const [compact, setCompact] = useState(false);
  const isMobile = useIsMobile();
  const router = useRouter();

  useEffect(() => {
    setWatchlist(loadJSON(WATCHLIST_KEY, []));
    setAlerts(loadJSON(ALERTS_KEY, []));
  }, []);

  useEffect(() => {
    saveJSON(WATCHLIST_KEY, watchlist);
  }, [watchlist]);

  useEffect(() => {
    saveJSON(ALERTS_KEY, alerts);
  }, [alerts]);

  const [statusError, setStatusError] = useState(null);
  useEffect(() => {
    getStatus()
      .then((s) => setLoggedIn(s.logged_in))
      .catch((e) => {
        setStatusError(e.message);
        setLoggedIn(false);
      });
  }, []);

  const [expiryError, setExpiryError] = useState(null);
  const [expirySessionExpired, setExpirySessionExpired] = useState(false);
  const [expiryNoBrokerToken, setExpiryNoBrokerToken] = useState(false);
  useEffect(() => {
    if (!loggedIn) return;
    setExpiry(null);
    setExpiries([]);
    getExpiries(symbol)
      .then((d) => {
        setExpiries(d.expiries);
        if (d.expiries.length) setExpiry(d.expiries[0]);
      })
      .catch((e) => {
        if (isAuthError(e)) setExpirySessionExpired(true);
        else if (e?.response?.status === 403) setExpiryNoBrokerToken(true);
        else setExpiryError(e.message);
      });
  }, [loggedIn, symbol]);

  const { chain, lastUpdated, error, mode, sessionExpired, noBrokerToken } = useChainFeed(symbol, expiry, !!loggedIn);

  // Day 44: classify the chain data state (deterministic; re-evaluated on a
  // periodic tick so a silently stalled feed is reclassified as stale).
  const [nowTick, setNowTick] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNowTick(Date.now()), 5000);
    return () => clearInterval(t);
  }, []);
  const chainSt = chainState({
    chain,
    lastUpdated: lastUpdated ? lastUpdated.getTime() : null,
    feedError: error || null,
    noBrokerToken,
    sessionExpired,
    nowMs: nowTick,
  });

  // Phase 7.6: GEX snapshot capture with sweep enrichment for gamma flip / walls
  const { analytics: gexAnalytics, captureCount: gexCaptureCount, latestSnapshot: gexSnapshot } = useGexCapture(chain, {
    symbol,
    persistToBackend: !!loggedIn,
    loadHistory: !!loggedIn,
    enableSweep: true,
  });

  const [centeredKey, setCenteredKey] = useState(null);
  const scrollRef = useRef(null);

  const spot = chain ? chain.underlying_spot_price : null;
  let atmStrike = null;
  if (chain && spot != null && chain.chain.length) {
    atmStrike = chain.chain.reduce((closest, row) =>
      Math.abs(row.strike - spot) < Math.abs(closest.strike - spot) ? row : closest
    ).strike;
  }

  const pcr = chain ? putCallRatio(chain.chain) : null;
  const maxPain = chain ? maxPainStrike(chain.chain) : null;
  const oiMax = chain ? maxOI(chain.chain) : 0;
  const totals = chain ? oiTotals(chain.chain) : null;

  // Center the view on the ATM strike once per symbol+expiry (not on every refresh)
  useEffect(() => {
    if (!chain || !scrollRef.current || atmStrike === null || atmStrike === undefined) return;
    const key = `${symbol}-${expiry}`;
    if (centeredKey === key) return;
    const el = scrollRef.current.querySelector('[data-atm="true"]');
    if (el) {
      el.scrollIntoView({ block: "center" });
      setCenteredKey(key);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chain, symbol, expiry]);

  // Evaluate price alerts on every chain update
  useEffect(() => {
    if (!chain) return;
    setAlerts((prev) => {
      const { alerts: next, fired } = evaluateAlerts(prev, chain.chain, symbol, expiry);
      if (fired.length) {
        setFiredToasts((t) => [...t, ...fired]);
        if (typeof Notification !== "undefined" && Notification.permission === "granted") {
          fired.forEach((f) => new Notification("Price alert", { body: `${describeAlert(f)} — LTP ${f.ltp}` }));
        }
      }
      return fired.length ? next : prev;
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chain]);

  const isWatched = (strike, type) =>
    watchlist.some((w) => w.strike === strike && w.type === type && w.expiry === expiry && (w.symbol ?? "NIFTY") === symbol);

  const toggleWatch = (strike, type) => {
    setWatchlist((prev) => {
      const match = (w) => w.strike === strike && w.type === type && w.expiry === expiry && (w.symbol ?? "NIFTY") === symbol;
      if (prev.some(match)) return prev.filter((w) => !match(w));
      return [...prev, { strike, type, expiry, symbol }];
    });
  };

  const addAlert = (w, condition, level) => {
    if (typeof Notification !== "undefined" && Notification.permission === "default") {
      Notification.requestPermission();
    }
    setAlerts((prev) => [...prev, makeAlert({ symbol: w.symbol ?? "NIFTY", expiry: w.expiry, strike: w.strike, type: w.type, condition, level })]);
  };

  const removeAlert = (id) => setAlerts((prev) => prev.filter((a) => a.id !== id));

  const enrichedWatchlist = watchlist.map((w) => {
    if (!chain || w.expiry !== expiry || (w.symbol ?? "NIFTY") !== symbol) return { ...w, ltp: null };
    const row = chain.chain.find((r) => r.strike === w.strike);
    const ltp = row ? (w.type === "call" ? row.call.ltp : row.put.ltp) : null;
    return { ...w, ltp };
  });

  if (loggedIn === null) return <Centered>Checking login…</Centered>;
  if (statusError) return <Centered>Something went wrong: {statusError}</Centered>;
  if (loggedIn === false)
    return (
      <Centered>
        Not logged in.{" "}
        <a href="/" style={{ color: C.gold }}>
          Go back and log in
        </a>
        .
      </Centered>
    );
  // Phase A fix: Distinguish StrikeNova session expiry from broker token absence.
  // - noBrokerToken/expiryNoBrokerToken: valid session, no broker → show Connect Broker
  // - sessionExpired/expirySessionExpired: StrikeNova session invalid → show SessionExpired
  if (noBrokerToken || expiryNoBrokerToken) {
    return (
      <Centered>
        <div style={{ textAlign: "center", maxWidth: 400 }}>
          <div style={{ fontSize: 18, fontWeight: 700, color: C.text, marginBottom: 12 }}>
            No Broker Connected
          </div>
          <div style={{ fontSize: 14, color: C.muted, marginBottom: 20, lineHeight: 1.6 }}>
            You're signed in to StrikeNova, but market data requires a broker connection.
            Connect your Upstox account to view the option chain.
          </div>
          <button
            onClick={() => router.push("/settings")}
            style={{
              padding: "10px 24px",
              borderRadius: 8,
              border: "none",
              background: C.gold,
              color: "#0B0E14",
              fontSize: 14,
              fontWeight: 700,
              cursor: "pointer",
              fontFamily: "inherit",
            }}
          >
            Connect Broker
          </button>
        </div>
      </Centered>
    );
  }
  if (sessionExpired || expirySessionExpired) return <SessionExpired />;
  if ((error || expiryError) && !chain) return <Centered>Something went wrong: {error || expiryError}</Centered>;
  if (!chain) return <DashboardSkeleton isMobile={isMobile} />;

  const useCompact = compact || isMobile;
  const feedIsStale = chainSt.key === "stale" || chainSt.key === "stale-with-error";
  let feedStatusLabel = "Market data polling";
  if (feedIsStale) feedStatusLabel = "Last available snapshot";
  else if (mode === "live") feedStatusLabel = "Live market feed";
  // Derived once so the hero badge and the banner can never disagree.
  let feedModeLabel = "POLLING";
  if (feedIsStale) feedModeLabel = "DELAYED";
  else if (mode === "live") feedModeLabel = "LIVE";

  // Build table rows (highest strike first) with a spot-marker row inserted
  // at the right position
  const displayChain = [...chain.chain].sort((a, b) => b.strike - a.strike);
  const tableItems = [];
  displayChain.forEach((row, i) => {
    const prevRow = displayChain[i - 1];
    if (spot != null && prevRow && prevRow.strike > spot && row.strike < spot) {
      tableItems.push({ kind: "spot", value: spot });
    }
    tableItems.push({ kind: "row", data: row });
  });

  const colCount = useCompact ? 9 : 21;

  const totalOI = totals ? totals.callOI + totals.putOI : 0;
  const callShare = totalOI > 0 ? (totals.callOI / totalOI) * 100 : 0;
  const putShare = totalOI > 0 ? (totals.putOI / totalOI) * 100 : 0;

  const jumpToAtm = () => {
    const container = scrollRef.current;
    if (!container) return;
    const el = container.querySelector('[data-atm="true"]');
    if (!el) return;
    const offset =
      el.getBoundingClientRect().top -
      container.getBoundingClientRect().top +
      container.scrollTop -
      container.clientHeight / 2 +
      el.clientHeight / 2;
    container.scrollTo({ top: Math.max(0, offset), behavior: "smooth" });
  };

  return (
    <div className="sn-dashboard-page" style={{ padding: isMobile ? 10 : 20, "--sn-text": C.text, "--sn-muted": C.muted, "--sn-faint": C.faint, "--sn-surface": C.surface, "--sn-surface2": C.surface2, "--sn-border": C.border, "--sn-gold": C.gold, "--sn-green": C.green, "--sn-red": C.red, "--sn-violet": COLOR.intelligence }}>
      <TopNav active="chain" />

      {/* Day 44: successful-but-stale states — with or without a feed error. */}
      {feedIsStale && (
        <div className="sn-dashboard-banner sn-dashboard-banner-stale">
          {chainSt.key === "stale-with-error"
            ? `Live update failed: ${chainSt.detail} — showing the last loaded data.`
            : "Live data is delayed — the feed has not updated recently. Showing the last received snapshot."}
        </div>
      )}

      {firedToasts.length > 0 && (
        <div style={{ marginBottom: 12 }}>
          {firedToasts.map((f) => (
            <div key={f.id} className="sn-dashboard-banner sn-dashboard-banner-alert">
              <span>
                <span style={{ color: C.gold, fontWeight: 700 }}>ALERT</span> {describeAlert(f)} — LTP {f.ltp}
              </span>
              <button onClick={() => setFiredToasts((t) => t.filter((x) => x.id !== f.id))} style={{ background: "none", border: "none", color: C.muted, cursor: "pointer", fontSize: 14 }}>
                ×
              </button>
            </div>
          ))}
        </div>
      )}

      <header className="sn-dashboard-hero">
        <div className="sn-dashboard-heading">
          <div className="sn-dashboard-eyebrow">MARKET INTELLIGENCE <span>／</span> {symbol}</div>
          <h1>Option Chain</h1>
          <p>
            {expiry ? `${formatExpiry(expiry)} expiry` : "Awaiting expiry"} ·{" "}
            {chain.chain.length.toLocaleString("en-IN")} strikes · Calls left, puts right
          </p>
        </div>
        <div className={`sn-feed-status sn-feed-status-${feedIsStale ? "stale" : "current"}`}>
          <span className="sn-feed-status-dot" />
          <div>
            <strong>{feedStatusLabel}</strong>
            <span>{lastUpdated ? `Updated ${lastUpdated.toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit", second: "2-digit" })}` : "Waiting for the first market update"}</span>
          </div>
          <span className="sn-feed-status-mode">{feedModeLabel}</span>
        </div>
      </header>

      <section className="sn-dashboard-controls" aria-label="Option chain controls">
        <div className="sn-symbol-control">
          <span className="sn-control-label">INDEX</span>
          <SymbolTabs symbol={symbol} onChange={setSymbol} />
        </div>
        <div className="sn-dashboard-control-actions">
          <label className="sn-expiry-control">
            <span className="sn-control-label">EXPIRY</span>
            <select aria-label="Option expiry date" value={expiry ?? ""} onChange={(e) => setExpiry(e.target.value)} className="sn-expiry-select">
              {expiries.map((exp) => (
                <option key={exp} value={exp}>
                  {formatExpiry(exp)}
                </option>
              ))}
            </select>
          </label>
          {!isMobile && (
            <label className="sn-compact-control">
              <input type="checkbox" checked={compact} onChange={(e) => setCompact(e.target.checked)} />
              <span>Compact view</span>
            </label>
          )}
        </div>
      </section>

      <section className="sn-market-summary" aria-label="Market summary">
        <div className="sn-market-summary-heading">
          <span className="sn-dashboard-eyebrow">MARKET SNAPSHOT</span>
          <span className="sn-market-summary-meta">
            {symbol} · {expiry ? formatExpiry(expiry) : "—"} · {chain.chain.length.toLocaleString("en-IN")} strikes
          </span>
        </div>
        <div className="sn-market-metric-grid">
          <article className="sn-metric-cell sn-metric-cell-spot">
            <span className="sn-metric-label">SPOT</span>
            <strong className="sn-metric-value">{spot != null ? fmtIN(spot, 2) : "—"}</strong>
            <span className="sn-metric-detail">{symbol} underlying</span>
          </article>
          <article className="sn-metric-cell">
            <span className="sn-metric-label">PUT–CALL RATIO</span>
            <strong className="sn-metric-value">{pcr != null ? pcr.toFixed(2) : "—"}</strong>
            <span className="sn-metric-detail">Put OI ÷ call OI</span>
          </article>
          <article className="sn-metric-cell sn-metric-cell-pain">
            <span className="sn-metric-label">MAX PAIN</span>
            <strong className="sn-metric-value">{maxPain != null ? fmtIN(maxPain) : "—"}</strong>
            <span className="sn-metric-detail">OI-derived expiry strike</span>
          </article>
          <article className="sn-metric-cell">
            <span className="sn-metric-label">AT THE MONEY</span>
            <strong className="sn-metric-value">{atmStrike != null ? fmtIN(atmStrike) : "—"}</strong>
            <span className="sn-metric-detail">Nearest strike to spot</span>
          </article>
          <article className="sn-metric-cell sn-metric-cell-call">
            <span className="sn-metric-label">CALL OPEN INTEREST</span>
            <strong className="sn-metric-value">{totals ? fmtIN(totals.callOI) : "—"}</strong>
            <span className="sn-metric-share" aria-hidden="true">
              <i style={{ width: `${callShare}%` }} />
            </span>
            <span className="sn-metric-detail">
              {totalOI > 0 ? `${callShare.toFixed(0)}% of chain OI` : "Total call contracts"}
            </span>
          </article>
          <article className="sn-metric-cell sn-metric-cell-put">
            <span className="sn-metric-label">PUT OPEN INTEREST</span>
            <strong className="sn-metric-value">{totals ? fmtIN(totals.putOI) : "—"}</strong>
            <span className="sn-metric-share" aria-hidden="true">
              <i style={{ width: `${putShare}%` }} />
            </span>
            <span className="sn-metric-detail">
              {totalOI > 0 ? `${putShare.toFixed(0)}% of chain OI` : "Total put contracts"}
            </span>
          </article>
        </div>
      </section>

      <div className="sn-dashboard-workspace">
        <div className="sn-chain-panel" aria-label="Option chain">
          <div className="sn-panel-heading">
            <div>
              <span className="sn-dashboard-eyebrow">OPTIONS MARKET</span>
              <h2>{symbol} option chain</h2>
              <p>
                {expiry ? `${formatExpiry(expiry)} expiry` : "—"} · Calls, strike and puts aligned per row
              </p>
            </div>
            <div className="sn-chain-actions">
              {atmStrike != null && (
                <span className="sn-chain-chip sn-chain-chip-atm">ATM <b>{fmtIN(atmStrike)}</b></span>
              )}
              {maxPain != null && (
                <span className="sn-chain-chip sn-chain-chip-mp">MAX PAIN <b>{fmtIN(maxPain)}</b></span>
              )}
              {atmStrike != null && (
                <button type="button" className="sn-chain-jump" onClick={jumpToAtm}>
                  Jump to ATM
                </button>
              )}
            </div>
          </div>
          <div ref={scrollRef} className="sn-chain-scroll">
            <table className={`sn-chain-table${useCompact ? " sn-chain-table-compact" : ""}`}>
            <thead className="sn-chain-table-head">
              <tr className="sn-chain-group-header">
                <th colSpan={(colCount - 1) / 2} className="sn-chain-group-call">CALLS</th>
                <th className="sn-chain-group-strike" aria-label="Strike price"></th>
                <th colSpan={(colCount - 1) / 2} className="sn-chain-group-put">PUTS</th>
              </tr>
              {useCompact ? (
                <tr className="sn-chain-column-header">
                  <th aria-label="Watch"></th>
                  <th title="Change in open interest">Chg OI</th>
                  <th title="Open interest">OI</th>
                  <th className="sn-col-ltp">LTP</th>
                  <th className="sn-col-strike">STRIKE</th>
                  <th className="sn-col-ltp">LTP</th>
                  <th title="Open interest">OI</th>
                  <th title="Change in open interest">Chg OI</th>
                  <th aria-label="Watch"></th>
                </tr>
              ) : (
                <tr className="sn-chain-column-header">
                  <th aria-label="Watch"></th>
                  <th>Delta</th>
                  <th>Gamma</th>
                  <th>Theta</th>
                  <th>Vega</th>
                  <th>IV</th>
                  <th>Volume</th>
                  <th>Chg OI</th>
                  <th title="Open interest">OI</th>
                  <th className="sn-col-ltp">LTP</th>
                  <th className="sn-col-strike">STRIKE</th>
                  <th className="sn-col-ltp">LTP</th>
                  <th title="Open interest">OI</th>
                  <th>Chg OI</th>
                  <th>Volume</th>
                  <th>IV</th>
                  <th>Vega</th>
                  <th>Theta</th>
                  <th>Gamma</th>
                  <th>Delta</th>
                  <th aria-label="Watch"></th>
                </tr>
              )}
            </thead>
            <tbody>
              {tableItems.length === 0 && (
                <tr>
                  <td colSpan={colCount} className="sn-chain-empty">
                    No strikes returned for this expiry. The chain populates as soon as the feed delivers {symbol} contracts.
                  </td>
                </tr>
              )}
              {tableItems.map((item, idx) =>
                item.kind === "spot" ? (
                  <tr key={`spot-${idx}`} className="sn-spot-marker-row">
                    <td colSpan={colCount}>
                      <div className="sn-spot-marker-content">
                        <span className="sn-spot-marker-label">SPOT</span>
                        <span className="sn-spot-marker-value">{fmtIN(item.value, 2)}</span>
                      </div>
                    </td>
                  </tr>
                ) : (
                  <Row
                    key={item.data.strike}
                    row={item.data}
                    compact={useCompact}
                    oiMax={oiMax}
                    isATM={item.data.strike === atmStrike}
                    isMaxPain={item.data.strike === maxPain}
                    isWatchedCall={isWatched(item.data.strike, "call")}
                    isWatchedPut={isWatched(item.data.strike, "put")}
                    onToggleCall={() => toggleWatch(item.data.strike, "call")}
                    onTogglePut={() => toggleWatch(item.data.strike, "put")}
                  />
                )
              )}
            </tbody>
          </table>
          </div>
        </div>

        <div className="sn-dashboard-support">
          <div className="sn-gex-panel">
            <GexProfileChart
              analytics={gexAnalytics}
              latestSnapshot={gexSnapshot}
              atmStrike={atmStrike}
              isMobile={isMobile}
            />
          </div>

          <div className="sn-watchlist-panel" aria-label="Watchlist and alerts">
          <div className="sn-panel-heading sn-watchlist-heading">
            <div>
              <span className="sn-dashboard-eyebrow">PERSONAL MONITORING</span>
              <h2>Watchlist &amp; alerts</h2>
              <p>Strikes you are tracking</p>
            </div>
            <span className="sn-watchlist-count">{enrichedWatchlist.length}</span>
          </div>
          {enrichedWatchlist.length === 0 ? (
            <div className="sn-watchlist-empty">
              <span aria-hidden="true">☆</span>
              Star a strike in the chain to pin it here, then set a price alert on it.
            </div>
          ) : (
            <div className="sn-watchlist-list">
              {enrichedWatchlist.map((w) => (
                <WatchlistItem
                  key={`${w.symbol}-${w.strike}-${w.type}-${w.expiry}`}
                  item={w}
                  alerts={alerts.filter(
                    (a) => a.strike === w.strike && a.type === w.type && a.expiry === w.expiry && a.symbol === (w.symbol ?? "NIFTY")
                  )}
                  onRemove={() => toggleWatch(w.strike, w.type)}
                  onAddAlert={addAlert}
                  onRemoveAlert={removeAlert}
                />
              ))}
            </div>
          )}
          </div>
        </div>
      </div>

    </div>
  );
}

function DashboardSkeleton({ isMobile }) {
  return (
    <div
      className="sn-dashboard-page sn-dashboard-skeleton"
      style={{ padding: isMobile ? 10 : 20, "--sn-surface": C.surface, "--sn-surface2": C.surface2, "--sn-border": C.border, "--sn-gold": C.gold }}
      aria-busy="true"
    >
      <div className="sn-skeleton-hero">
        <div>
          <div className="sn-skeleton-block sn-skeleton-eyebrow" />
          <div className="sn-skeleton-block sn-skeleton-title" />
        </div>
        <div className="sn-skeleton-block sn-skeleton-status" />
      </div>
      <div className="sn-skeleton-strip">
        {[0, 1, 2, 3, 4, 5].map((i) => (
          <div key={i} className="sn-skeleton-block" />
        ))}
      </div>
      <div className="sn-skeleton-panel">
        <div className="sn-skeleton-block sn-skeleton-panel-head" />
        {[0, 1, 2, 3, 4, 5, 6, 7].map((i) => (
          <div key={i} className="sn-skeleton-line" />
        ))}
      </div>
      <span className="sn-skeleton-caption">Loading option chain…</span>
    </div>
  );
}

function OICell({ oi, oiMax, side }) {
  const pct = oiMax > 0 && oi != null ? Math.min(100, (oi / oiMax) * 100) : 0;
  return (
    <td className={`sn-oi-cell sn-oi-cell-${side}`}>
      <span className="sn-oi-bar" aria-hidden="true" style={{ width: `${pct}%` }} />
      <span className="sn-oi-value">{fmtIN(oi)}</span>
    </td>
  );
}

function Row({ row, compact, oiMax, isATM, isMaxPain, isWatchedCall, isWatchedPut, onToggleCall, onTogglePut }) {
  const c = row.call;
  const p = row.put;
  return (
    <tr className="sn-chain-row" data-atm={isATM ? "true" : undefined} data-max-pain={isMaxPain ? "true" : undefined}>
      <td className="sn-star-cell">
        <StarButton active={isWatchedCall} onClick={onToggleCall} label={`Watch call at ${row.strike}`} />
      </td>
      {!compact && (
        <>
          <td className="sn-num">{fmtDecimal(c.delta, 3)}</td>
          <td className="sn-num">{fmtDecimal(c.gamma, 5)}</td>
          <td className="sn-num">{fmtDecimal(c.theta, 2)}</td>
          <td className="sn-num">{fmtDecimal(c.vega, 2)}</td>
          <td className="sn-num">{fmtDecimal(c.iv, 2)}</td>
          <td className="sn-num">{fmtIN(c.volume)}</td>
        </>
      )}
      <td className={chgClass(c.chg_oi)}>{fmtChg(c.chg_oi)}</td>
      <OICell oi={c.oi} oiMax={oiMax} side="call" />
      <td className="sn-ltp sn-ltp-call">{fmtDecimal(c.ltp, 2)}</td>
      <td className="sn-strike-cell">
        <span className="sn-strike-value">{fmtIN(row.strike)}</span>
        {isATM && (
          <span className="sn-strike-tag sn-strike-tag-atm" title="At the money">ATM</span>
        )}
        {isMaxPain && (
          <span className="sn-strike-tag sn-strike-tag-mp" title="Max pain strike">MP</span>
        )}
      </td>
      <td className="sn-ltp sn-ltp-put">{fmtDecimal(p.ltp, 2)}</td>
      <OICell oi={p.oi} oiMax={oiMax} side="put" />
      <td className={chgClass(p.chg_oi)}>{fmtChg(p.chg_oi)}</td>
      {!compact && (
        <>
          <td className="sn-num">{fmtIN(p.volume)}</td>
          <td className="sn-num">{fmtDecimal(p.iv, 2)}</td>
          <td className="sn-num">{fmtDecimal(p.vega, 2)}</td>
          <td className="sn-num">{fmtDecimal(p.theta, 2)}</td>
          <td className="sn-num">{fmtDecimal(p.gamma, 5)}</td>
          <td className="sn-num">{fmtDecimal(p.delta, 3)}</td>
        </>
      )}
      <td className="sn-star-cell">
        <StarButton active={isWatchedPut} onClick={onTogglePut} label={`Watch put at ${row.strike}`} />
      </td>
    </tr>
  );
}

function WatchlistItem({ item, alerts, onRemove, onAddAlert, onRemoveAlert }) {
  const [showForm, setShowForm] = useState(false);
  const [condition, setCondition] = useState("above");
  const [level, setLevel] = useState("");

  const submit = () => {
    const parsed = Number(level);
    if (!parsed && parsed !== 0) return;
    onAddAlert(item, condition, parsed);
    setLevel("");
    setShowForm(false);
  };

  return (
    <div className="sn-watch-item">
      <div className="sn-watch-item-main">
        <div className="sn-watch-item-id">
          <span className="sn-watch-item-name">
            {item.symbol ?? "NIFTY"} <b>{item.strike}</b> {item.type === "call" ? "CE" : "PE"}
          </span>
          <span className="sn-watch-item-expiry">{formatExpiry(item.expiry)}</span>
        </div>
        <div className="sn-watch-item-actions">
          <span className={`sn-watch-item-ltp sn-watch-item-ltp-${item.type}`}>
            {item.ltp != null ? fmtDecimal(item.ltp, 2) : "—"}
          </span>
          <button
            type="button"
            onClick={() => setShowForm((s) => !s)}
            title="Add price alert"
            aria-label="Add price alert"
            className={`sn-watch-icon${showForm ? " is-active" : ""}`}
          >
            ⏰
          </button>
          <button
            type="button"
            onClick={onRemove}
            title="Remove from watchlist"
            aria-label="Remove from watchlist"
            className="sn-watch-icon"
          >
            ×
          </button>
        </div>
      </div>

      {alerts.map((a) => (
        <div key={a.id} className={`sn-watch-alert${a.triggeredAt ? " is-fired" : ""}`}>
          <span>
            {a.condition === "above" ? "≥" : "≤"} {a.level} {a.triggeredAt ? "· fired" : ""}
          </span>
          <button type="button" onClick={() => onRemoveAlert(a.id)} aria-label="Remove alert" className="sn-watch-icon">
            ×
          </button>
        </div>
      ))}

      {showForm && (
        <div className="sn-watch-form">
          <select value={condition} onChange={(e) => setCondition(e.target.value)} aria-label="Alert condition">
            <option value="above">LTP ≥</option>
            <option value="below">LTP ≤</option>
          </select>
          <input
            type="number"
            value={level}
            onChange={(e) => setLevel(e.target.value)}
            placeholder="price"
            aria-label="Alert price level"
          />
          <button type="button" onClick={submit}>
            Set
          </button>
        </div>
      )}
    </div>
  );
}

function StarButton({ active, onClick, label }) {
  return (
    <button
      type="button"
      onClick={onClick}
      title={label}
      aria-label={label}
      aria-pressed={active}
      className={`sn-star${active ? " is-active" : ""}`}
    >
      {active ? "★" : "☆"}
    </button>
  );
}
