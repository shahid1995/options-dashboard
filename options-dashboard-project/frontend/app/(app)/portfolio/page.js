"use client";
/**
 * Performance Centre (/portfolio)
 *
 * Explains how the paper account and strategies have performed. It composes the
 * existing `CapitalPanel` and `PortfolioAnalyticsPanel` — the same analytics and
 * capital contracts the app already used — and adds a page header and
 * section framing. No new calculation is introduced here, and a metric is only
 * shown when its data exists (the panels already render "—"/Unavailable).
 */
import { useEffect, useState, useCallback } from "react";
import {
  getStatus,
  getPaperCapital,
  getPaperAnalytics,
  getPaperPositionsFiltered,
  isAuthError,
} from "@/lib/api";
import { captureSessionFromUrl } from "@/lib/session";
import { C, useIsMobile, SessionExpired } from "@/lib/ui";
import PageHeader from "@/components/app/PageHeader";
import Icon from "@/components/app/NavIcons";
import { LoadingState, ErrorState } from "@/components/app/DataState";
import CapitalPanel from "../paper/CapitalPanel";
import PortfolioAnalyticsPanel from "../paper/PortfolioAnalyticsPanel";

function SectionHeading({ children, hint }) {
  return (
    <div style={{ marginBottom: 10 }}>
      <div style={{ fontSize: 11.5, fontWeight: 800, letterSpacing: 1, textTransform: "uppercase", color: C.muted }}>
        {children}
      </div>
      {hint ? <div style={{ fontSize: 12, color: C.faint, marginTop: 3 }}>{hint}</div> : null}
    </div>
  );
}

export default function PerformanceCentrePage() {
  const isMobile = useIsMobile();
  const [loggedIn, setLoggedIn] = useState(null);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [error, setError] = useState(null);

  const [capital, setCapital] = useState(null);
  const [capitalError, setCapitalError] = useState(null);
  const [analytics, setAnalytics] = useState(null);
  const [analyticsError, setAnalyticsError] = useState(null);
  const [positionsLtp, setPositionsLtp] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    captureSessionFromUrl();
    getStatus()
      .then((s) => setLoggedIn(!!s.logged_in))
      .catch((e) => {
        if (isAuthError(e)) setSessionExpired(true);
        setLoggedIn(false);
      });
  }, []);

  const loadPortfolio = useCallback(async () => {
    setLoading(true);
    try {
      const [analyticsData, capitalData, positionsData] = await Promise.all([
        getPaperAnalytics(),
        getPaperCapital(),
        getPaperPositionsFiltered({ all: true, limit: 500 }),
      ]);
      setAnalytics(analyticsData);
      setCapital(capitalData);
      setPositionsLtp(positionsData);
      setCapitalError(null);
      setAnalyticsError(null);
    } catch (e) {
      if (isAuthError(e)) {
        setSessionExpired(true);
        return;
      }
      setCapitalError(e.message);
      setAnalyticsError(e.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (loggedIn) loadPortfolio();
  }, [loggedIn, loadPortfolio]);

  if (loggedIn === null) return <LoadingState message="Checking your session…" />;
  if (sessionExpired) return <SessionExpired />;
  if (loggedIn === false) {
    return <ErrorState title="You are not signed in" message="Sign in to StrikeNova to open the Performance Centre." />;
  }
  if (error && !capital && !analytics) return <ErrorState message={error} onRetry={loadPortfolio} />;

  return (
    <div>
      <PageHeader
        eyebrow="Paper trading"
        title="Performance Centre"
        purpose="How the paper account and strategies have performed — capital, equity, drawdown and trade statistics."
        isMobile={isMobile}
        actions={
          <button
            type="button"
            onClick={loadPortfolio}
            disabled={loading}
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 8,
              fontSize: 12.5,
              fontWeight: 700,
              color: C.gold,
              background: C.strategyDim,
              border: `1px solid rgba(201,161,90,0.4)`,
              borderRadius: 8,
              padding: "8px 14px",
              cursor: loading ? "default" : "pointer",
              opacity: loading ? 0.55 : 1,
              fontFamily: "inherit",
            }}
          >
            <Icon name="refresh" size={14} color={C.gold} />
            {loading ? "Refreshing…" : "Refresh"}
          </button>
        }
      />

      <div style={{ display: "flex", flexDirection: "column", gap: 20 }}>
        <section aria-label="Capital and account overview">
          <SectionHeading hint="Server-reported capital, source and availability. Unavailable values show “—”, never zero.">
            Capital &amp; account overview
          </SectionHeading>
          <CapitalPanel capital={capital} loading={loading} error={capitalError} />
        </section>

        <section aria-label="Performance analytics">
          <SectionHeading hint="Realized vs unrealized P&L, equity curve, drawdown, strategy performance and trade statistics.">
            Performance analytics
          </SectionHeading>
          <PortfolioAnalyticsPanel
            analytics={analytics}
            positionsWithLtp={positionsLtp}
            capital={capital}
            loading={loading}
            error={analyticsError}
          />
        </section>
      </div>
    </div>
  );
}
