"use client";
/**
 * Market Explorer (/market)
 *
 * Research an underlying and move into a selected option chain.
 * Three subviews via `?tab=`:
 *   - overview     (instrument list, market state, quote freshness)
 *   - chain        (the option chain, re-homed from the old dashboard)
 *   - watchlists   (user-owned watchlist + price alerts, no duplicated polling)
 *
 * The chain itself is `components/market/OptionChainSurface`, which owns the
 * single `useChainFeed` subscription. This page adds no second feed or poller.
 */
import { Suspense, useEffect, useMemo, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { getStatus, getExpiries, isAuthError, getPaperCapital } from "@/lib/api";
import { captureSessionFromUrl } from "@/lib/session";
import { C, SYMBOLS, fmtIN, useIsMobile, SessionExpired } from "@/lib/ui";
import { useMarketStatus } from "@/components/MarketStatusProvider";
import { useChainFeed } from "@/lib/useChainFeed";
import { priceModeLabel } from "@/lib/marketStatus";
import PageHeader from "@/components/app/PageHeader";
import Icon from "@/components/app/NavIcons";
import { StatusPill, marketLabel, marketTone } from "@/components/app/StatusPill";
import { LoadingState, EmptyState, ErrorState, NeedsConnection } from "@/components/app/DataState";
import OptionChainSurface from "@/components/market/OptionChainSurface";
import TabBar from "@/components/app/TabBar";

const TABS = [
  { key: "overview", label: "Overview" },
  { key: "chain", label: "Option Chain" },
  { key: "watchlists", label: "Watchlists & Alerts" },
];

function OverviewPanel({ symbol, onChangeSymbol, expiries, expiry, onChangeExpiry, isMobile, expiryLoading, expiryError, noBrokerToken, onRetryExpiries }) {
  const { status: marketStatus, marketStatus: statusPayload } = useMarketStatus();
  const { chain, lastUpdated, error, mode, sessionExpired: feedSessionExpired, noBrokerToken: feedNoBrokerToken } = useChainFeed(symbol, expiry, !!expiry);

  const spot = chain?.underlying_spot_price ?? null;
  const priceMode = priceModeLabel(marketStatus);
  const hasQuote = spot != null;

  return (
    <div
      role="tabpanel"
      id="market-panel-overview"
      aria-labelledby="market-tab-overview"
      style={{ display: "grid", gridTemplateColumns: isMobile ? "1fr" : "1fr 1fr", gap: 16 }}
    >
      {feedSessionExpired ? (
        <div style={{ gridColumn: "1 / -1" }}><SessionExpired /></div>
      ) : feedNoBrokerToken || noBrokerToken ? (
        <div style={{ gridColumn: "1 / -1" }}>
          <NeedsConnection
            title="Connect market data"
            message="Market data access is not connected. Add the read-only Analytics Token in Connections."
            actionLabel="Open Connections"
            href="/brokers"
          />
        </div>
      ) : expiryError ? (
        <div style={{ gridColumn: "1 / -1" }}>
          <ErrorState message={expiryError} onRetry={onRetryExpiries} />
        </div>
      ) : expiryLoading ? (
        <div style={{ gridColumn: "1 / -1" }}>
          <LoadingState message="Loading available expiries…" />
        </div>
      ) : null}
      <section style={{ background: C.surface, border: `1px solid ${C.border}`, borderRadius: 12, padding: 16 }}>
        <div style={{ fontSize: 11, fontWeight: 800, letterSpacing: 1, textTransform: "uppercase", color: C.muted, marginBottom: 12 }}>
          Underlying snapshot
        </div>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 12 }}>
          {SYMBOLS.map((s) => (
            <button
              key={s}
              type="button"
              onClick={() => onChangeSymbol(s)}
              aria-pressed={symbol === s}
              style={{
                fontSize: 12,
                fontWeight: symbol === s ? 700 : 500,
                padding: "6px 12px",
                borderRadius: 8,
                border: `1px solid ${symbol === s ? C.gold : C.border}`,
                background: symbol === s ? C.strategyDim : "transparent",
                color: symbol === s ? C.gold : C.muted,
                cursor: "pointer",
                fontFamily: "inherit",
              }}
            >
              {s}
            </button>
          ))}
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
          <div style={{ background: C.surfaceDeep, border: `1px solid ${C.border}`, borderRadius: 10, padding: "10px 12px" }}>
            <div style={{ fontSize: 10.5, fontWeight: 700, letterSpacing: 0.7, textTransform: "uppercase", color: C.muted }}>
              {symbol} spot
            </div>
            <div style={{ fontSize: 22, fontWeight: 800, color: C.gold, marginTop: 3 }}>
              {hasQuote ? fmtIN(spot, 2) : "—"}
            </div>
            <div style={{ fontSize: 11, color: C.faint, marginTop: 3 }}>
              {hasQuote ? `Price basis: ${priceMode}` : "Connect market data to load quotes"}
            </div>
          </div>
          <div style={{ background: C.surfaceDeep, border: `1px solid ${C.border}`, borderRadius: 10, padding: "10px 12px" }}>
            <div style={{ fontSize: 10.5, fontWeight: 700, letterSpacing: 0.7, textTransform: "uppercase", color: C.muted }}>
              Market session
            </div>
            <div style={{ marginTop: 6 }}>
              <StatusPill tone={marketTone(marketStatus)} label={marketLabel(marketStatus)} />
            </div>
            <div style={{ fontSize: 11, color: C.faint, marginTop: 6 }}>
              {statusPayload?.message || "Authoritative market-status provider"}
            </div>
          </div>
        </div>
        <div style={{ marginTop: 14, display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
          <label htmlFor="me-expiry" style={{ fontSize: 11.5, color: C.muted, fontWeight: 600 }}>
            Expiry
          </label>
          <select
            id="me-expiry"
            value={expiry ?? ""}
            onChange={(e) => onChangeExpiry(e.target.value)}
            disabled={expiries.length === 0}
            style={{
              background: C.surface,
              color: C.text,
              border: `1px solid ${C.border}`,
              borderRadius: 8,
              padding: "6px 10px",
              fontSize: 12.5,
              fontFamily: "inherit",
            }}
          >
            {expiries.length === 0 ? <option value="">No expiries available</option> : null}
            {expiries.map((exp) => (
              <option key={exp} value={exp}>
                {exp}
              </option>
            ))}
          </select>
          {lastUpdated ? (
            <span style={{ fontSize: 11, color: C.muted, marginLeft: "auto" }}>
              <Icon name="refresh" size={12} color={C.faint} />{" "}
              {mode === "live" ? "Live" : "Polling"} · {lastUpdated.toLocaleTimeString("en-IN")}
            </span>
          ) : null}
        </div>
        {error ? (
          <div style={{ marginTop: 10, fontSize: 12, color: C.negative }}>Live update issue: {error}</div>
        ) : null}
      </section>

      <section style={{ background: C.surface, border: `1px solid ${C.border}`, borderRadius: 12, padding: 16 }}>
        <div style={{ fontSize: 11, fontWeight: 800, letterSpacing: 1, textTransform: "uppercase", color: C.muted, marginBottom: 12 }}>
          What this workspace covers
        </div>
        <ul style={{ margin: 0, paddingLeft: 18, color: C.muted, fontSize: 13, lineHeight: 1.9 }}>
          <li>Option chain with live OI, change in OI, volume and Greeks.</li>
          <li>Watchlists and price alerts for the contracts you care about.</li>
          <li>GEX Intelligence for market-structure context on the chain you select.</li>
        </ul>
        <div style={{ marginTop: 14, display: "flex", gap: 8, flexWrap: "wrap" }}>
          <a
            href="/gex"
            style={{
              fontSize: 12.5,
              fontWeight: 700,
              color: C.gold,
              textDecoration: "none",
              border: `1px solid rgba(201,161,90,0.4)`,
              borderRadius: 8,
              padding: "8px 14px",
            }}
          >
            Open GEX Intelligence →
          </a>
          <a
            href="/paper"
            style={{
              fontSize: 12.5,
              fontWeight: 700,
              color: C.text,
              textDecoration: "none",
              border: `1px solid ${C.border}`,
              borderRadius: 8,
              padding: "8px 14px",
            }}
          >
            Open Strategy Lab →
          </a>
        </div>
      </section>
    </div>
  );
}

function MarketExplorerPageInner() {
  const isMobile = useIsMobile();
  const router = useRouter();
  const searchParams = useSearchParams();
  const requestedTab = searchParams.get("tab") || "overview";
  const initialTab = TABS.some((t) => t.key === requestedTab) ? requestedTab : "overview";
  const [tab, setTab] = useState(initialTab);

  // Keep local tab state in sync with shared/reloaded URLs and browser history.
  useEffect(() => {
    setTab(initialTab);
  }, [initialTab]);

  const changeTab = (nextTab) => {
    setTab(nextTab);
    const params = new URLSearchParams(searchParams.toString());
    if (nextTab === "overview") params.delete("tab");
    else params.set("tab", nextTab);
    const query = params.toString();
    router.replace(query ? `/market?${query}` : "/market", { scroll: false });
  };

  const [loggedIn, setLoggedIn] = useState(null);
  const [statusError, setStatusError] = useState(null);
  const [statusRetry, setStatusRetry] = useState(0);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [symbol, setSymbol] = useState("NIFTY");
  const [expiries, setExpiries] = useState([]);
  const [expiry, setExpiry] = useState(null);
  const [expiryError, setExpiryError] = useState(null);
  const [expiryLoading, setExpiryLoading] = useState(false);
  const [expiryRetry, setExpiryRetry] = useState(0);
  const [noBrokerToken, setNoBrokerToken] = useState(false);

  useEffect(() => {
    captureSessionFromUrl();
    let cancelled = false;
    getStatus()
      .then((s) => {
        if (cancelled) return;
        setStatusError(null);
        setLoggedIn(!!s.logged_in);
        if (!s.logged_in) setSessionExpired(true);
      })
      .catch((e) => {
        if (cancelled) return;
        if (isAuthError(e)) {
          setSessionExpired(true);
          setLoggedIn(false);
        } else {
          setStatusError(e.message || "Could not verify your session");
        }
      });
    return () => { cancelled = true; };
  }, [statusRetry]);

  // Expiries are fetched only for the Overview snapshot. The chain surface owns
  // its own symbol/expiry selection and the single chain feed, so this page
  // never issues a parallel chain request.
  useEffect(() => {
    if (!loggedIn || tab !== "overview") return;
    let cancelled = false;
    setExpiryLoading(true);
    setExpiry(null);
    setExpiries([]);
    setExpiryError(null);
    setNoBrokerToken(false);
    getExpiries(symbol)
      .then((d) => {
        if (cancelled) return;
        const next = Array.isArray(d.expiries) ? d.expiries : [];
        setExpiries(next);
        if (next.length) setExpiry(next[0]);
      })
      .catch((e) => {
        if (cancelled) return;
        if (isAuthError(e)) setSessionExpired(true);
        else if (e?.response?.status === 403) setNoBrokerToken(true);
        else setExpiryError(e.message || "Could not load expiries");
      })
      .finally(() => {
        if (!cancelled) setExpiryLoading(false);
      });
    return () => { cancelled = true; };
  }, [loggedIn, symbol, tab, expiryRetry]);

  const changeSymbol = (nextSymbol) => {
    if (nextSymbol === symbol) return;
    setSymbol(nextSymbol);
    setExpiry(null);
    setExpiries([]);
  };

  const tabForPanel = tab === "watchlists" ? "watchlists" : "chain";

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
  if (sessionExpired) return <SessionExpired />;
  if (loggedIn === null) return <LoadingState message="Checking your session…" />;
  if (loggedIn === false) {
    return (
      <ErrorState
        title="You are not signed in"
        message="Sign in to StrikeNova to open the Market Explorer."
      />
    );
  }

  return (
    <div>
      <PageHeader
        eyebrow="Market Explorer"
        title="Market Explorer"
        purpose="Research an underlying, read the option chain and set your watchlist."
        isMobile={isMobile}
        actions={
          <>
            <span style={{ fontSize: 12, color: C.muted, alignSelf: "center" }}>
              Instrument: <strong style={{ color: C.text }}>{symbol}</strong>
            </span>
          </>
        }
      />

      <TabBar label="Market Explorer views" idPrefix="market" tabs={TABS} active={tab} onChange={changeTab} />

      {tab === "overview" && (
        <OverviewPanel
          symbol={symbol}
          onChangeSymbol={changeSymbol}
          expiries={expiries}
          expiry={expiry}
          onChangeExpiry={setExpiry}
          isMobile={isMobile}
          expiryLoading={expiryLoading}
          expiryError={expiryError}
          noBrokerToken={noBrokerToken}
          onRetryExpiries={() => setExpiryRetry((value) => value + 1)}
        />
      )}

      {(tab === "chain" || tab === "watchlists") && (
        <div
          role="tabpanel"
          id={`market-panel-${tab}`}
          aria-labelledby={`market-tab-${tab}`}
        >
          <OptionChainSurface
            panel={tabForPanel}
            compactHeader
            symbol={symbol}
            onSymbolChange={setSymbol}
          />
        </div>
      )}
    </div>
  );
}

// Next.js requires useSearchParams() to sit inside a Suspense boundary for the
// static prerender pass. The inner component owns the page; this wrapper only
// provides the boundary.
export default function MarketExplorerPage() {
  return (
    <Suspense fallback={<div style={{ padding: 24, color: "#98A1B6", fontSize: 13 }}>Loading market...</div>}>
      <MarketExplorerPageInner />
    </Suspense>
  );
}
