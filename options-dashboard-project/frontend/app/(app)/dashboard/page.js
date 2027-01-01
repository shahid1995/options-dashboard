"use client";
/**
 * Home — Command Centre (/dashboard)
 *
 * Answers "what is happening, what needs my attention, and where do I go
 * next?" It is NOT the option-chain screen (that lives at /market?tab=chain).
 *
 * Every value shown here comes from an existing backend-backed endpoint or the
 * shared market-status provider. Missing values stay explicitly unavailable —
 * never zero-filled, never fabricated. Identity, market-data access and broker
 * connection are shown as three independent states.
 */
import { Suspense, useEffect, useState, useCallback, useRef } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import {
  getMe,
  getPaperCapital,
  getPaperOrdersFiltered,
  getAnalyticsTokenStatus,
  getBrokerProfile,
  getGexRegime,
  isAuthError,
} from "@/lib/api";
import { C, fmtIN, useIsMobile } from "@/lib/ui";
import { useSessionStatus } from "@/lib/useSessionStatus";
import { useMarketStatus } from "@/components/MarketStatusProvider";
import { useChainFeed } from "@/lib/useChainFeed";
import { useGexCapture } from "@/lib/useGexCapture";
import { useExpirySelection } from "@/lib/useExpirySelection";
import { capitalDisplay } from "@/lib/capital";
import { fmtGex } from "@/lib/gexFormatting";
import { priceModeLabel } from "@/lib/marketStatus";
import { ANALYTICS_TOKEN_STATES, analyticsTokenState } from "@/lib/analyticsToken";
import PageHeader from "@/components/app/PageHeader";
import Icon from "@/components/app/NavIcons";
import { StatusPill, marketLabel, marketTone, brokerTone, brokerLabel } from "@/components/app/StatusPill";
import { LoadingState, EmptyState, ErrorState, StaleBanner } from "@/components/app/DataState";

const PANEL = {
  background: C.surface,
  border: `1px solid ${C.border}`,
  borderRadius: 12,
  padding: 16,
  minWidth: 0,
};

const money = (v) => (v == null || !Number.isFinite(v) ? "—" : `₹${fmtIN(v, 2)}`);
const signed = (v) =>
  v == null || !Number.isFinite(v) ? "—" : `${v >= 0 ? "+" : "−"}₹${fmtIN(Math.abs(v), 2)}`;

const fmtSnapshotTime = (value) => {
  if (!value) return "timestamp unavailable";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "timestamp unavailable" : date.toLocaleString("en-IN", { timeZone: "Asia/Kolkata" });
};

function PanelTitle({ children, action }) {
  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 8,
        marginBottom: 12,
      }}
    >
      <div
        style={{
          fontSize: 11,
          fontWeight: 800,
          letterSpacing: 1,
          textTransform: "uppercase",
          color: C.muted,
        }}
      >
        {children}
      </div>
      {action || null}
    </div>
  );
}

function Tile({ label, value, color, hint }) {
  return (
    <div
      style={{
        background: C.surfaceDeep,
        border: `1px solid ${C.border}`,
        borderRadius: 10,
        padding: "10px 12px",
        minWidth: 0,
      }}
    >
      <div
        style={{
          fontSize: 10.5,
          fontWeight: 700,
          letterSpacing: 0.7,
          textTransform: "uppercase",
          color: C.muted,
        }}
      >
        {label}
      </div>
      <div
        style={{
          fontSize: 19,
          fontWeight: 800,
          color: color || C.text,
          marginTop: 3,
          whiteSpace: "nowrap",
          overflow: "hidden",
          textOverflow: "ellipsis",
        }}
      >
        {value}
      </div>
      {hint ? <div style={{ fontSize: 11, color: C.faint, marginTop: 3 }}>{hint}</div> : null}
    </div>
  );
}

function QuickAction({ href, icon, label, primary }) {
  return (
    <a
      href={href}
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 8,
        fontSize: 12.5,
        fontWeight: 700,
        textDecoration: "none",
        borderRadius: 8,
        padding: "9px 14px",
        color: primary ? "#0B0E14" : C.text,
        background: primary ? C.gold : C.surface,
        border: `1px solid ${primary ? C.gold : C.border}`,
      }}
    >
      <Icon name={icon} size={15} color={primary ? "#0B0E14" : C.muted} />
      {label}
    </a>
  );
}

/* ---------- Connection / attention block ---------- */

function ConnectionRow({ icon, label, tone, value, detail, href, actionLabel }) {
  return (
    <div
      style={{
        display: "flex",
        alignItems: "flex-start",
        gap: 10,
        padding: "10px 0",
        borderBottom: `1px solid ${C.borderSubtle}`,
      }}
    >
      <div style={{ marginTop: 2 }}>
        <Icon name={icon} size={16} color={C.muted} />
      </div>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          <span style={{ fontSize: 13, fontWeight: 600, color: C.text }}>{label}</span>
          <StatusPill tone={tone} label={value} />
        </div>
        {detail ? (
          <div style={{ fontSize: 12, color: C.muted, marginTop: 4, lineHeight: 1.55 }}>{detail}</div>
        ) : null}
      </div>
      {href ? (
        <a
          href={href}
          style={{
            fontSize: 12,
            fontWeight: 700,
            color: C.gold,
            textDecoration: "none",
            whiteSpace: "nowrap",
            alignSelf: "center",
          }}
        >
          {actionLabel || "Manage"}
        </a>
      ) : null}
    </div>
  );
}

function HomeCommandCentreInner() {
  const isMobile = useIsMobile();
  const { status: marketStatus, marketStatus: statusPayload } = useMarketStatus();

  // Compatibility: the old option-chain landing was `/dashboard`. Old deep links
  // such as `/dashboard?view=chain` are forwarded to the Market Explorer chain,
  // so `/dashboard` never ambiguously renders two different page types.
  const router = useRouter();
  const searchParams = useSearchParams();
  const viewParam = searchParams?.get("view");
  useEffect(() => {
    if (viewParam === "chain") router.replace("/market?tab=chain");
  }, [viewParam, router]);

  const { loggedIn, setLoggedIn, sessionExpired, setSessionExpired, statusError, setStatusError, statusRetry, setStatusRetry } = useSessionStatus();

  const [user, setUser] = useState(null);
  const [capital, setCapital] = useState(null);
  const [capitalError, setCapitalError] = useState(null);
  const [orders, setOrders] = useState(null);
  const [ordersError, setOrdersError] = useState(null);
  const [analyticsToken, setAnalyticsToken] = useState(null);
  const [analyticsTokenError, setAnalyticsTokenError] = useState(null);
  const [brokerProfile, setBrokerProfile] = useState(null);
  const [brokerError, setBrokerError] = useState(null);
  const [regime, setRegime] = useState(null);
  const [regimeError, setRegimeError] = useState(null);
  const [loading, setLoading] = useState(true);
  const loadRequestIdRef = useRef(0);

  // Instrument context for the live quote/GEX summary (existing chain hook).
  const [symbol] = useState("NIFTY");
  const handleExpiryAuthError = useCallback(() => {
    setSessionExpired(true);
    setLoggedIn(false);
  }, [setSessionExpired, setLoggedIn]);
  const { expiries, expiry, expiryError, expiryLoading, retryExpiries } = useExpirySelection(
    symbol,
    !!loggedIn,
    { onAuthError: handleExpiryAuthError }
  );

  const {
    chain,
    lastUpdated,
    error: chainError,
    mode: feedMode,
    sessionExpired: chainSessionExpired,
  } = useChainFeed(symbol, expiry, !!loggedIn && !!expiry);

  // Existing GEX snapshot hook: live snapshot only, no extra polling loop.
  // Do not load persisted history here: GexRingBuffer.load() advances the
  // capture gate from the saved snapshot time, which can block the first live
  // capture while latestSnapshot is still null. This dashboard shows live GEX
  // from the current chain and historical regime from the separate endpoint.
  const { latestSnapshot } = useGexCapture(chain, {
    symbol,
    expiry,
    persistToBackend: false,
    loadHistory: false,
    enableSweep: true,
  });

  const loadAll = useCallback(async () => {
    const requestId = ++loadRequestIdRef.current;
    setLoading(true);
    const results = await Promise.allSettled([
      getMe(),
      getPaperCapital(),
      getPaperOrdersFiltered({ limit: 6 }),
      getAnalyticsTokenStatus(),
      getBrokerProfile(false),
      getGexRegime({ limit: 1 }),
    ]);
    if (requestId !== loadRequestIdRef.current) return;
    const [me, cap, ord, at, broker, reg] = results;

    if (me.status === "fulfilled") setUser(me.value);
    else if (isAuthError(me.reason)) {
      setSessionExpired(true);
      setLoading(false);
      return;
    }

    if (cap.status === "fulfilled") {
      setCapital(cap.value);
      setCapitalError(null);
    } else setCapitalError(cap.reason?.message || "Capital unavailable");

    if (ord.status === "fulfilled") {
      setOrders(ord.value);
      setOrdersError(null);
    } else setOrdersError(ord.reason?.message || "Orders unavailable");

    if (at.status === "fulfilled") {
      setAnalyticsToken(at.value);
      setAnalyticsTokenError(null);
    } else {
      setAnalyticsToken(null);
      setAnalyticsTokenError(at.reason?.message || "Market-data status unavailable");
    }
    if (broker.status === "fulfilled") {
      setBrokerProfile(broker.value);
      setBrokerError(null);
    } else {
      // A failed refresh must not keep presenting the previous profile as the
      // current connected state. The error now owns the broker status until a
      // later refresh succeeds.
      setBrokerProfile(null);
      setBrokerError(broker.reason?.message || "Broker status unavailable");
    }

    if (reg.status === "fulfilled") {
      setRegime(reg.value);
      setRegimeError(null);
    } else setRegimeError(reg.reason?.message || "GEX regime unavailable");

    setLoading(false);
  }, []);

  useEffect(() => {
    if (loggedIn) loadAll();
  }, [loggedIn, loadAll]);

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

  if (loggedIn === null) {
    return <LoadingState message="Checking your session…" />;
  }

  if (sessionExpired || chainSessionExpired) {
    return (
      <div style={{ padding: "40px 0" }}>
        <ErrorState
          title="Your session has expired"
          message="Sign in again to continue. Your account security settings are unchanged."
        />
        <div style={{ textAlign: "center" }}>
          <a href="/" style={{ color: C.gold, fontWeight: 700, fontSize: 13 }}>
            Return to sign in
          </a>
        </div>
      </div>
    );
  }

  if (!loggedIn) {
    return (
      <div style={{ padding: "40px 0" }}>
        <ErrorState
          title="You are not signed in"
          message="Sign in to StrikeNova to open your market workspace."
        />
        <div style={{ textAlign: "center" }}>
          <a href="/" style={{ color: C.gold, fontWeight: 700, fontSize: 13 }}>
            Go to sign in
          </a>
        </div>
      </div>
    );
  }

  const cap = capitalDisplay(capital);
  const spot = chain?.underlying_spot_price ?? null;
  const priceMode = priceModeLabel(marketStatus);
  const connected = brokerProfile?.profile != null;
  const brokerFailure = brokerProfile?.error || brokerError;
  const brokerState = connected
    ? "connected"
    : /EXPIRED/i.test(String(brokerProfile?.error || "")) || brokerProfile?.session_expired || brokerProfile?.expired
      ? "expired"
      : brokerFailure
        ? "error"
        : "not_connected";
  const analyticsState = analyticsTokenState(analyticsToken);
  const analyticsConnected = analyticsState === ANALYTICS_TOKEN_STATES.CONNECTED;
  const analyticsValue = analyticsTokenError
    ? "Unavailable"
    : analyticsConnected
      ? "Connected"
      : analyticsState === ANALYTICS_TOKEN_STATES.INVALID
        ? "Invalid token"
        : analyticsState === ANALYTICS_TOKEN_STATES.ENTITLEMENT
          ? "No market data access"
          : analyticsState === ANALYTICS_TOKEN_STATES.FORBIDDEN
            ? "Access denied"
            : analyticsState === ANALYTICS_TOKEN_STATES.UNVERIFIED
            ? "Unverified"
            : "Not connected";
  const analyticsDetail = analyticsTokenError
    ? analyticsTokenError
    : analyticsConnected
      ? "Read-only analytics token is verified and configured."
      : analyticsState === ANALYTICS_TOKEN_STATES.INVALID
        ? analyticsToken?.message || "Upstox rejected the stored Analytics Token. Replace it in Connections."
        : analyticsState === ANALYTICS_TOKEN_STATES.ENTITLEMENT
          ? analyticsToken?.message || "Upstox refused market-data access for this token. Check permissions or plan."
          : analyticsState === ANALYTICS_TOKEN_STATES.FORBIDDEN
            ? analyticsToken?.message || "Upstox returned HTTP 403 (access denied) for this token. Check the token and app permissions."
            : analyticsState === ANALYTICS_TOKEN_STATES.UNVERIFIED
              ? analyticsToken?.message || "A token is stored, but Upstox validity could not be confirmed."
              : "Connect read-only market data to load quotes. This is separate from broker access.";

  const latestRegime = regime?.regimes?.length ? regime.regimes[regime.regimes.length - 1] : null;
  // Keep the live chain metric independent from the last persisted regime
  // observation; missing live GEX must remain unavailable, not be backfilled
  // with a historical value from a different observation.
  // Only a capture produced from the active option-chain payload counts as
  // live. Persisted snapshots loaded into the ring buffer never set
  // latestSnapshot, so they cannot be presented as live Net GEX.
  // A capture is fresh only when its timestamp is valid and younger than two
  // capture cycles (10 minutes); older or invalid captures are stale.
  const GEX_LIVE_FRESHNESS_MS = 10 * 60 * 1000;
  const now = Date.now();
  const captureTime =
    latestSnapshot?.capturedAt != null ? new Date(latestSnapshot.capturedAt).getTime() : Number.NaN;
  const isFreshCapture =
    latestSnapshot != null &&
    !chainError &&
    Number.isFinite(captureTime) &&
    captureTime <= now &&
    now - captureTime <= GEX_LIVE_FRESHNESS_MS &&
    Number.isFinite(latestSnapshot.netGex);
  const netGex = isFreshCapture ? latestSnapshot.netGex : null;
  const gexStatusHint =
    netGex != null
      ? "Calculated from the current option-chain payload"
      : latestSnapshot
        ? "Live GEX capture is stale"
        : "Live chain GEX unavailable";

  const recentOrders = Array.isArray(orders?.orders)
    ? orders.orders
    : Array.isArray(orders)
      ? orders
      : [];

  const displayName = user?.display_name || user?.email || "Trader";

  return (
    <div>
      <PageHeader
        eyebrow="Command Centre"
        title={`Welcome back, ${displayName}`}
        purpose="See the market, understand the structure, build the strategy, control the risk."
        isMobile={isMobile}
        actions={
          <>
            <QuickAction href="/market?tab=chain" icon="market" label="Open Market Explorer" primary />
            <QuickAction href="/paper" icon="lab" label="New Strategy" />
            <QuickAction href="/paper-desk" icon="desk" label="Paper Desk" />
          </>
        }
      />

      {/* Market snapshot row */}
      <section aria-label="Market snapshot" style={{ marginBottom: 16 }}>
        <div
          style={{
            display: "grid",
            gridTemplateColumns: isMobile ? "repeat(2, 1fr)" : "repeat(4, 1fr)",
            gap: 10,
          }}
        >
          <Tile
            label="Market session"
            value={marketLabel(marketStatus)}
            color={
              marketStatus === "open" ? C.green : marketStatus === "closed" ? C.red : C.warning
            }
            hint={statusPayload?.message || "From the authoritative market-status provider"}
          />
          <Tile
            label="Data freshness"
            value={chainSessionExpired ? "SESSION EXPIRED" : chainError ? (lastUpdated ? "STALE" : "UNAVAILABLE") : lastUpdated ? priceMode : "UNAVAILABLE"}
            color={chainSessionExpired ? C.red : chainError ? C.warning : lastUpdated ? C.info : C.faint}
            hint={
              chainError
                ? `Last successful update ${lastUpdated ? lastUpdated.toLocaleTimeString("en-IN") : "unavailable"}; refresh failed.`
                : lastUpdated
                  ? `Last update ${lastUpdated.toLocaleTimeString("en-IN")}`
                  : "No market data loaded yet"
            }
          />
          <Tile
            label={`${symbol} spot`}
            value={spot != null ? fmtIN(spot, 2) : "—"}
            color={C.gold}
            hint={
              spot != null
                ? chain?.expiry_date
                  ? `Expiry ${chain.expiry_date}`
                  : "Underlying price"
                : expiryError
                  ? "Expiry list unavailable; retry loading"
                  : expiryLoading
                    ? "Loading expiries…"
                    : expiries.length === 0
                      ? `No expiries available for ${symbol}`
                      : "Connect market data to load quotes"
            }
          />
          <Tile
            label="Live chain Net GEX"
            value={netGex != null ? fmtGex(netGex) : "—"}
            color={C.intelligence}
            hint={gexStatusHint}
          />
        </div>
        {expiryError ? (
          <div
            role="alert"
            style={{
              marginTop: 10,
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 10,
              flexWrap: "wrap",
              padding: "8px 12px",
              borderRadius: 8,
              border: `1px solid ${C.red}44`,
              background: "rgba(225,82,82,0.08)",
              color: C.red,
              fontSize: 12,
              lineHeight: 1.5,
            }}
          >
            <span>Expiry list unavailable: {expiryError}</span>
            <button
              type="button"
              onClick={() => { void retryExpiries(); }}
              disabled={expiryLoading}
              style={{
                fontSize: 11.5,
                fontWeight: 700,
                color: C.gold,
                background: C.surface,
                border: `1px solid ${C.border}`,
                borderRadius: 6,
                padding: "4px 10px",
                cursor: expiryLoading ? "default" : "pointer",
                opacity: expiryLoading ? 0.6 : 1,
              }}
            >
              {expiryLoading ? "Retrying…" : "Retry"}
            </button>
          </div>
        ) : null}
        {chainError ? (
          <div style={{ marginTop: 10 }}>
            <StaleBanner>
              Market-data refresh failed: {chainError}. The displayed values are the last successfully loaded state, not a live feed.
            </StaleBanner>
          </div>
        ) : null}
      </section>

      <div
        style={{
          display: "grid",
          gridTemplateColumns: isMobile ? "1fr" : "minmax(0, 1.6fr) minmax(0, 1fr)",
          gap: 16,
          alignItems: "start",
        }}
      >
        {/* Left column */}
        <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
          {/* Market intelligence */}
          <section style={PANEL} aria-label="Market intelligence">
            <PanelTitle
              action={
                <a href="/gex" style={{ fontSize: 12, fontWeight: 700, color: C.gold, textDecoration: "none" }}>
                  Open GEX Intelligence →
                </a>
              }
            >
              Market intelligence
            </PanelTitle>
            {netGex != null || latestRegime ? (
              <div
                style={{
                  display: "grid",
                  gridTemplateColumns: isMobile ? "1fr" : "repeat(2, 1fr)",
                  gap: 10,
                }}
              >
                <Tile
                  label="Live chain Net GEX"
                  value={netGex != null ? fmtGex(netGex) : "—"}
                  color={C.intelligence}
                  hint="Gamma × OI × spot² × 0.01 (CE +, PE −)"
                />
                <Tile
                  label="Historical gamma regime"
                  value={latestRegime ? String(latestRegime.regime).replace(/_/g, " ") : "—"}
                  color={
                    latestRegime?.regime === "POSITIVE_GAMMA"
                      ? C.green
                      : latestRegime?.regime === "NEGATIVE_GAMMA"
                        ? C.red
                        : C.muted
                  }
                  hint={
                    latestRegime
                      ? `Last stored observation: ${fmtSnapshotTime(latestRegime.timestamp)}${latestRegime.regimeTransition ? ` · Transition: ${latestRegime.regimeTransition}` : ""}`
                      : "No stored gamma-regime observation"
                  }
                />
              </div>
            ) : regimeError ? (
              <ErrorState message={regimeError} onRetry={loadAll} />
            ) : loading ? (
              <LoadingState compact message="Loading market structure…" />
            ) : (
              <EmptyState
                icon="gex"
                title="No market-structure data yet"
                message="GEX intelligence appears once a captured snapshot exists for this instrument."
              />
            )}
          </section>

          {/* Paper account */}
          <section style={PANEL} aria-label="Paper account">
            <PanelTitle
              action={
                <a
                  href="/paper-desk"
                  style={{ fontSize: 12, fontWeight: 700, color: C.gold, textDecoration: "none" }}
                >
                  Open Paper Desk →
                </a>
              }
            >
              Paper account
            </PanelTitle>
            {loading ? (
              <LoadingState compact message="Loading paper account…" />
            ) : capitalError ? (
              <ErrorState message={capitalError} onRetry={loadAll} />
            ) : (
              <div
                style={{
                  display: "grid",
                  gridTemplateColumns: isMobile ? "repeat(2, 1fr)" : "repeat(3, 1fr)",
                  gap: 10,
                }}
              >
                <Tile
                  label="Available cash"
                  value={money(cap.paperAvailableCash.value)}
                  color={C.text}
                  hint="Server-reported paper cash"
                />
                <Tile
                  label="Capital used"
                  value={money(cap.capitalUsed.value)}
                  color={C.gold}
                  hint="Open premium outlay"
                />
                <Tile
                  label="Starting capital"
                  value={money(cap.paperStartingCapital.value)}
                  color={C.muted}
                  hint="Simulated account"
                />
              </div>
            )}
          </section>

          {/* Recent paper activity */}
          <section style={PANEL} aria-label="Recent paper activity">
            <PanelTitle
              action={
                <a
                  href="/paper-desk?tab=orders"
                  style={{ fontSize: 12, fontWeight: 700, color: C.gold, textDecoration: "none" }}
                >
                  All orders →
                </a>
              }
            >
              Recent paper activity
            </PanelTitle>
            {loading ? (
              <LoadingState compact message="Loading recent activity…" />
            ) : ordersError ? (
              <ErrorState message={ordersError} onRetry={loadAll} />
            ) : recentOrders.length === 0 ? (
              <EmptyState
                icon="desk"
                title="No paper activity yet"
                message="Submitted paper strategies and their confirmed orders appear here."
              />
            ) : (
              <div style={{ overflowX: "auto" }}>
                <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12.5 }}>
                  <thead>
                    <tr style={{ textAlign: "left", color: C.muted, fontSize: 10.5 }}>
                      <th style={{ padding: "6px 8px" }}>Instrument</th>
                      <th style={{ padding: "6px 8px" }}>Side</th>
                      <th style={{ padding: "6px 8px" }}>Qty</th>
                      <th style={{ padding: "6px 8px" }}>Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {recentOrders.slice(0, 6).map((o, i) => (
                      <tr key={o.id ?? o.order_id ?? i} style={{ borderTop: `1px solid ${C.borderSubtle}` }}>
                        <td style={{ padding: "7px 8px", color: C.text, whiteSpace: "nowrap" }}>
                          {o.symbol} {o.strike} {String(o.option_type || "").toUpperCase()}
                        </td>
                        <td style={{ padding: "7px 8px", color: C.muted }}>{o.action || o.side}</td>
                        <td style={{ padding: "7px 8px", color: C.text, fontVariantNumeric: "tabular-nums" }}>
                          {o.quantity ?? "—"}
                        </td>
                        <td style={{ padding: "7px 8px", color: C.muted }}>{o.status}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>

        {/* Right column */}
        <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
          {/* Attention / connections */}
          <section style={PANEL} aria-label="Connections and attention">
            <PanelTitle
              action={
                <a
                  href="/brokers"
                  style={{ fontSize: 12, fontWeight: 700, color: C.gold, textDecoration: "none" }}
                >
                  Connections →
                </a>
              }
            >
              Connections &amp; attention
            </PanelTitle>
            <ConnectionRow
              icon="user"
              label="StrikeNova identity"
              tone="positive"
              value="Signed in"
              detail={user?.email ? `Signed in as ${user.email}` : "Platform session is active."}
              href="/settings"
              actionLabel="Security"
            />
            <ConnectionRow
              icon="market"
              label="Market data access"
              tone={analyticsTokenError ? "neutral" : analyticsConnected ? "positive" : "warning"}
              value={analyticsValue}
              detail={analyticsDetail}
              href="/brokers"
              actionLabel={analyticsState === ANALYTICS_TOKEN_STATES.NOT_CONNECTED ? "Connect" : "Manage"}
            />
            <ConnectionRow
              icon="connections"
              label="Broker connection"
              tone={brokerTone(brokerState)}
              value={brokerLabel(brokerState)}
              detail={
                connected
                  ? "Broker OAuth session is active for broker-dependent capabilities."
                  : brokerProfile?.message || (brokerProfile?.error
                    ? String(brokerProfile.error).replace(/_/g, " ")
                    : brokerError || "Connect a broker separately for broker-dependent capabilities. Strategy drafting stays available.")
              }
              href="/brokers"
              actionLabel="Manage"
            />
            <ConnectionRow
              icon="strategies"
              label="Saved strategies"
              tone="neutral"
              value="Library"
              detail="Templates and drafts you save appear in My Strategies."
              href="/strategies"
              actionLabel="Open"
            />
          </section>

          {/* Watchlist shortcut */}
          <section style={PANEL} aria-label="Watchlist">
            <PanelTitle
              action={
                <a
                  href="/market?tab=watchlists"
                  style={{ fontSize: 12, fontWeight: 700, color: C.gold, textDecoration: "none" }}
                >
                  Watchlists &amp; alerts →
                </a>
              }
            >
              Watchlist
            </PanelTitle>
            <div style={{ fontSize: 12.5, color: C.muted, lineHeight: 1.6 }}>
              Pin strikes in Market Explorer and set price alerts. Your watched contracts and their
              alert state live in Watchlists &amp; Alerts.
            </div>
            <div style={{ marginTop: 12 }}>
              <QuickAction href="/market?tab=watchlists" icon="star" label="Manage watchlist" />
            </div>
          </section>
        </div>
      </div>
    </div>
  );
}

// Next.js requires useSearchParams() to sit inside a Suspense boundary for the
// static prerender pass. The inner component owns the page; this wrapper only
// provides the boundary.
export default function HomeCommandCentre() {
  return (
    <Suspense fallback={<div style={{ padding: 24, color: "#98A1B6", fontSize: 13 }}>Loading workspace...</div>}>
      <HomeCommandCentreInner />
    </Suspense>
  );
}
