"use client";
/**
 * Connections Centre (/brokers)
 *
 * Makes three INDEPENDENT connection states understandable and diagnosable:
 *   1. StrikeNova Identity     — platform sign-in (never implies broker access)
 *   2. Market Data Access      — read-only Analytics Token
 *   3. Broker Connection       — Upstox OAuth/API broker access
 *
 * Never displays credentials or token values. The broker and analytics-token
 * forms are the existing `BrokerSection` / `AnalyticsTokenSection` from Settings,
 * composed here rather than reimplemented.
 */
import { useEffect, useState, useCallback, useMemo } from "react";
import {
  getAnalyticsTokenStatus,
  getBrokerProfile,
  getPaperCapital,
  getMarketStatus,
  isAuthError,
} from "@/lib/api";
import { ANALYTICS_TOKEN_STATES, analyticsTokenState } from "@/lib/analyticsToken";
import { captureSessionFromUrl } from "@/lib/session";
import { useAuth } from "@/lib/useAuth";
import { C, useIsMobile } from "@/lib/ui";
import PageHeader from "@/components/app/PageHeader";
import Icon from "@/components/app/NavIcons";
import { StatusPill } from "@/components/app/StatusPill";
import { LoadingState, ErrorState, Notice } from "@/components/app/DataState";
import BrokerConnectionPanel from "../paper/BrokerConnectionPanel";
import { BrokerSection, AnalyticsTokenSection } from "../settings/page";

const card = {
  background: C.surface,
  border: `1px solid ${C.border}`,
  borderRadius: 12,
  padding: 16,
  minWidth: 0,
};

/** Analytics-token status is read here; the existing section owns the form. */
function MarketDataAccessCard({ refreshKey = 0 }) {
  const [status, setStatus] = useState(null);
  const [error, setError] = useState(null);

  const check = useCallback(async () => {
    try {
      const result = await getAnalyticsTokenStatus();
      setStatus(result);
      setError(null);
    } catch (e) {
      setStatus(null);
      setError(e.message || "Could not check market data access");
    }
  }, [refreshKey]);

  useEffect(() => {
    check();
  }, [check]);

  const state = analyticsTokenState(status);
  const label = error
    ? "Unavailable"
    : status == null
      ? "Unknown"
      : state === ANALYTICS_TOKEN_STATES.CONNECTED
        ? "Connected"
        : state === ANALYTICS_TOKEN_STATES.INVALID
          ? "Invalid token"
          : state === ANALYTICS_TOKEN_STATES.ENTITLEMENT
            ? "No market data access"
            : state === ANALYTICS_TOKEN_STATES.FORBIDDEN
              ? "Access denied"
              : state === ANALYTICS_TOKEN_STATES.UNVERIFIED
              ? "Unverified"
              : "Not connected";
  const tone = error || status == null
    ? "neutral"
    : state === ANALYTICS_TOKEN_STATES.CONNECTED
      ? "positive"
      : "warning";
  return (
    <section style={card}>
      <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 6, flexWrap: "wrap" }}>
        <Icon name="market" size={18} color={C.info} />
        <h2 style={{ fontSize: 15, fontWeight: 700, margin: 0, color: C.text }}>Market Data Access</h2>
        <StatusPill tone={tone} label={label} />
      </div>
      <p style={{ fontSize: 12.5, color: C.muted, margin: "0 0 6px", lineHeight: 1.6 }}>
        Read-only analytics access used to load quotes and option chains. This is separate from
        broker trading access. The token value is never shown.
      </p>
      {!error && status != null && state !== ANALYTICS_TOKEN_STATES.CONNECTED && state !== ANALYTICS_TOKEN_STATES.NOT_CONNECTED ? (
        <div style={{ fontSize: 12, color: state === ANALYTICS_TOKEN_STATES.INVALID || state === ANALYTICS_TOKEN_STATES.ENTITLEMENT || state === ANALYTICS_TOKEN_STATES.FORBIDDEN ? C.negative : C.muted }}>
          {status?.message || (state === ANALYTICS_TOKEN_STATES.INVALID
            ? "Upstox rejected the stored Analytics Token. Replace it below."
            : state === ANALYTICS_TOKEN_STATES.ENTITLEMENT
              ? "Upstox refused market-data access for this token. Check permissions or plan."
              : state === ANALYTICS_TOKEN_STATES.FORBIDDEN
                ? "Upstox returned HTTP 403 (access denied) for this token. Check the token and app permissions."
                : "Stored token validity could not be confirmed.")}
        </div>
      ) : null}
      {error ? <div style={{ fontSize: 12, color: C.negative }}>{error}</div> : null}
    </section>
  );
}

export default function ConnectionsPage() {
  const isMobile = useIsMobile();
  const {
    user,
    isLoggedIn,
    loading: authLoading,
    error: authError,
    accountInactive,
    refresh: refreshAuth,
  } = useAuth();

  const [sessionExpired, setSessionExpired] = useState(false);
  const [marketDataRefreshKey, setMarketDataRefreshKey] = useState(0);
  const [brokerProfile, setBrokerProfile] = useState(null);
  const [brokerError, setBrokerError] = useState(null);
  const [brokerLoading, setBrokerLoading] = useState(false);
  const [capital, setCapital] = useState(null);
  const [marketStatus, setMarketStatus] = useState(null);
  const [checkedAt, setCheckedAt] = useState(null);

  useEffect(() => {
    captureSessionFromUrl();
  }, []);

  const loadBroker = useCallback(async (refresh = false) => {
    setBrokerLoading(true);
    try {
      const [profileResult, capitalResult, marketResult] = await Promise.all([
        getBrokerProfile(refresh),
        getPaperCapital(),
        getMarketStatus(),
      ]);
      setBrokerProfile(profileResult);
      setCapital(capitalResult);
      setMarketStatus(marketResult);
      const payloadStatus = String(profileResult?.status || "").toUpperCase();
      const payloadError = profileResult?.error || profileResult?.success === false || profileResult?.ok === false || ["ERROR", "FAILED"].includes(payloadStatus);
      const payloadMessage =
        typeof profileResult?.error === "string"
          ? profileResult.error
          : profileResult?.message || "Broker diagnostics returned an error";
      setBrokerError(payloadError ? String(payloadMessage) : null);
      setCheckedAt(new Date().toISOString());
    } catch (e) {
      if (isAuthError(e)) {
        setSessionExpired(true);
        return;
      }
      setBrokerError(e.message || "Failed to load broker profile");
    } finally {
      setBrokerLoading(false);
    }
  }, []);

  useEffect(() => {
    if (isLoggedIn) loadBroker(false);
  }, [isLoggedIn, loadBroker]);

  const brokerConnected = useMemo(
    () => (brokerProfile == null || brokerError ? null : brokerProfile.profile != null),
    [brokerProfile, brokerError]
  );

  if (authLoading) return <LoadingState message="Checking your session…" />;
  if (accountInactive) {
    return (
      <ErrorState
        title="Your account is not active"
        message="Your StrikeNova account is not active. Protected pages are unavailable. Retry after the account is reactivated."
        onRetry={refreshAuth}
      />
    );
  }
  if (!isLoggedIn && authError) {
    return (
      <ErrorState
        title="Could not check your session"
        message={authError}
        onRetry={refreshAuth}
      />
    );
  }
  if (sessionExpired) {
    return (
      <ErrorState
        title="Your session has expired"
        message="Sign in again to continue. Connection states are unchanged."
      />
    );
  }
  if (!isLoggedIn) {
    return (
      <ErrorState
        title="You are not signed in"
        message="Sign in to StrikeNova to manage your connections."
      />
    );
  }

  return (
    <div>
      <PageHeader
        eyebrow="Account"
        title="Connections"
        purpose="Platform identity, read-only market data and broker access are three separate connections."
        isMobile={isMobile}
      />

      {isLoggedIn && authError ? (
        <div style={{ marginBottom: 16 }}>
          <Notice tone="negative" icon="alert">
            <span style={{ display: "inline-flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              {authError}
              <button
                type="button"
                onClick={refreshAuth}
                style={{
                  fontSize: 11.5,
                  fontWeight: 700,
                  color: C.gold,
                  background: C.strategyDim,
                  border: "1px solid rgba(201,161,90,0.4)",
                  borderRadius: 6,
                  padding: "4px 10px",
                  cursor: "pointer",
                  fontFamily: "inherit",
                }}
              >
                Retry
              </button>
            </span>
          </Notice>
        </div>
      ) : null}

      <div style={{ display: "grid", gridTemplateColumns: isMobile ? "1fr" : "repeat(3, 1fr)", gap: 16, marginBottom: 16 }}>
        {/* 1. StrikeNova Identity */}
        <section style={card}>
          <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 6, flexWrap: "wrap" }}>
            <Icon name="user" size={18} color={C.gold} />
            <h2 style={{ fontSize: 15, fontWeight: 700, margin: 0, color: C.text }}>StrikeNova Identity</h2>
            <StatusPill tone={isLoggedIn ? "positive" : "warning"} label={isLoggedIn ? "Signed in" : "Signed out"} />
          </div>
          <p style={{ fontSize: 12.5, color: C.muted, margin: "0 0 10px", lineHeight: 1.6 }}>
            Your platform account. A platform login does not by itself connect market data or a broker.
          </p>
          <div style={{ fontSize: 12.5, color: C.text, fontWeight: 600, marginBottom: 10 }}>
            {user?.email || user?.display_name || "Signed in"}
          </div>
          <a href="/settings" style={{ fontSize: 12, fontWeight: 700, color: C.gold, textDecoration: "none" }}>
            Profile &amp; security settings →
          </a>
        </section>

        {/* 2. Market Data Access */}
        <MarketDataAccessCard refreshKey={marketDataRefreshKey} />

        {/* 3. Broker Connection summary */}
        <section style={card}>
          <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 6, flexWrap: "wrap" }}>
            <Icon name="connections" size={18} color={C.intelligence} />
            <h2 style={{ fontSize: 15, fontWeight: 700, margin: 0, color: C.text }}>Broker Connection</h2>
            <StatusPill
              tone={brokerConnected === true ? "positive" : brokerConnected === false ? "warning" : "neutral"}
              label={brokerConnected === true ? "Connected" : brokerConnected === false ? "Not connected" : "Unavailable"}
            />
          </div>
          <p style={{ fontSize: 12.5, color: C.muted, margin: "0 0 6px", lineHeight: 1.6 }}>
            Upstox broker access for broker-dependent capabilities. Credentials and tokens are never
            exposed here.
          </p>
          {brokerError ? (
            <div style={{ fontSize: 12, color: C.negative, marginTop: 6 }}>{brokerError}</div>
          ) : (
            <div style={{ fontSize: 11.5, color: C.faint }}>Managed by the account owner; server-side only.</div>
          )}
        </section>
      </div>

      {/* Detailed broker diagnostics (existing panel, read-only). */}
      <div style={{ marginBottom: 16 }}>
        {brokerLoading && !brokerProfile ? (
          <LoadingState message="Loading broker diagnostics…" />
        ) : (
          <BrokerConnectionPanel
            profile={brokerProfile}
            capital={capital}
            marketStatus={marketStatus}
            optionChain={null}
            loading={brokerLoading}
            error={brokerError}
            onRefresh={() => loadBroker(true)}
            checkedAt={checkedAt}
            defaultDetailsOpen={false}
          />
        )}
      </div>

      <div style={{ display: "grid", gridTemplateColumns: isMobile ? "1fr" : "1fr 1fr", gap: 16 }}>
        <div>
          <div style={{ fontSize: 11, fontWeight: 800, letterSpacing: 1, textTransform: "uppercase", color: C.muted, marginBottom: 10 }}>
            Connect broker
          </div>
          <BrokerSection
            connected={brokerError || brokerProfile == null ? null : brokerConnected}
            onStatusChange={() => loadBroker(true)}
          />
        </div>
        <div>
          <div style={{ fontSize: 11, fontWeight: 800, letterSpacing: 1, textTransform: "uppercase", color: C.muted, marginBottom: 10 }}>
            Connect market data
          </div>
          <AnalyticsTokenSection onStatusChange={() => setMarketDataRefreshKey((value) => value + 1)} />
        </div>
      </div>
    </div>
  );
}
