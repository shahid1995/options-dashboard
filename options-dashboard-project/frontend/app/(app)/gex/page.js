"use client";
/**
 * GEX Intelligence Dashboard — Phase 8D
 *
 * Dedicated page for historical GEX analytics, regime tracking,
 * gamma walls, gamma flip, and data quality.
 *
 * All GEX methodology follows the Phase 7.1 formula:
 *   raw_gex = gamma × OI × spot² × 0.01
 *   CE = +raw_gex
 *   PE = -raw_gex
 *
 * No directional trading signals. Market-structure intelligence only.
 */
import { useEffect, useState } from "react";
import { C, fmtIN, useIsMobile } from "@/lib/ui";
import { fmtGex } from "@/lib/gexFormatting";
import { AppPanel, SectionTitle } from "@/components/app/styles";
import {
  getGexHistory,
  getGexRegime,
  getGexFlip,
  getGexWalls,
  getGexDataQuality,
  isAuthError,
} from "@/lib/api";
import GexHistoryChart from "@/components/GexHistoryChart";
import GexRegimeTimeline from "@/components/GexRegimeTimeline";
import GexWallTracker from "@/components/GexWallTracker";
import GexFlipPanel from "@/components/GexFlipPanel";
import GexDataQualityPanel from "@/components/GexDataQualityPanel";
import GexCapturedSnapshotsPanel from "@/components/GexCapturedSnapshotsPanel";

// Number of independent GEX endpoints refreshed together by this page.
const GEX_ENDPOINT_COUNT = 5;

// Freshness is derived at render time (not memoized) so a failed refresh that
// leaves lastFetchTime untouched still ages visibly instead of staying LIVE.
function gexFreshness(lastFetchTime) {
  if (!lastFetchTime) return { label: "NO DATA", color: C.faint };
  const ageSec = (Date.now() - lastFetchTime) / 1000;
  if (ageSec < 30) return { label: "LIVE", color: C.green };
  if (ageSec < 120) return { label: `UPDATED ${Math.floor(ageSec)}s AGO`, color: C.gold };
  return { label: `STALE (${Math.floor(ageSec)}s)`, color: C.red };
}

export default function GexPage() {
  const isMobile = useIsMobile();
  const [loggedIn, setLoggedIn] = useState(null);
  const [activeTab, setActiveTab] = useState("overview");

  // Data states
  const [history, setHistory] = useState(null);
  const [regime, setRegime] = useState(null);
  const [flip, setFlip] = useState(null);
  const [walls, setWalls] = useState(null);
  const [quality, setQuality] = useState(null);
  const [lastFetchTime, setLastFetchTime] = useState(null);

  // Loading/error states
  const [loading, setLoading] = useState(true);
  const [errors, setErrors] = useState({});

  // Data freshness indicator. It advances only when at least one endpoint
  // returns fresh data; a failed refresh never makes stale data look live.
  const dataFreshness = gexFreshness(lastFetchTime);

  // Partial-failure indicator. Shown separately from freshness so successful
  // endpoints can refresh normally while failed ones remain visible.
  const failedEndpointCount = Object.keys(errors).length;
  const allEndpointsFailed = failedEndpointCount >= GEX_ENDPOINT_COUNT;
  const failureLabel = allEndpointsFailed
    ? `REFRESH FAILED · ${failedEndpointCount}/${GEX_ENDPOINT_COUNT} ENDPOINTS`
    : `PARTIAL DATA · ${failedEndpointCount}/${GEX_ENDPOINT_COUNT} ENDPOINTS FAILED`;

  // Check auth
  useEffect(() => {
    import("@/lib/api")
      .then(({ getStatus }) => getStatus())
      .then((s) => setLoggedIn(s.logged_in))
      .catch(() => setLoggedIn(false));
  }, []);

  // Fetch all GEX data, then auto-refresh every 60s while the page is visible.
  // Only one refresh is ever in flight: if a load outlives the 60s interval,
  // the tick is skipped instead of starting a second overlapping load, so an
  // older response can never overwrite newer data or its freshness timestamp.
  useEffect(() => {
    if (!loggedIn) return undefined;
    let cancelled = false;
    let inFlight = false;
    setLoading(true);
    setErrors({});

    const fetchData = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        // Each entry applies its own result so a successful endpoint updates
        // only its own data/error; a failed endpoint keeps its last valid data
        // and records its own error until a later refresh for it succeeds.
        const fetches = [
          ["history", () => getGexHistory({ limit: 500 }), setHistory],
          ["regime", () => getGexRegime({ limit: 500 }), setRegime],
          ["flip", () => getGexFlip({ limit: 200 }), setFlip],
          ["walls", () => getGexWalls({ limit: 200, top_n: 5 }), setWalls],
          ["quality", () => getGexDataQuality(), setQuality],
        ];

        for (const [key, fn, apply] of fetches) {
          try {
            const data = await fn();
            if (cancelled) return;
            apply(data ?? null);
            setErrors((prev) => {
              if (!(key in prev)) return prev;
              const next = { ...prev };
              delete next[key];
              return next;
            });
            // Freshness advances only when a fresh, valid result arrived.
            setLastFetchTime(Date.now());
          } catch (e) {
            if (cancelled) return;
            if (isAuthError(e)) {
              setLoggedIn(false);
              return;
            }
            setErrors((prev) => ({ ...prev, [key]: e.message }));
          }
        }

        if (cancelled) return;
        setLoading(false);
      } finally {
        inFlight = false;
      }
    };

    // Initial load; any rejection is handled inside fetchData's per-fetch catch.
    void fetchData();

    // Auto-refresh every 60 seconds if the page is visible. The interval lives
    // in the effect so the cleanup below actually clears it on unmount.
    const refreshTimer = setInterval(() => {
      if (!document.hidden) void fetchData();
    }, 60000);

    return () => {
      cancelled = true;
      clearInterval(refreshTimer);
    };
  }, [loggedIn]);

  if (loggedIn === null) {
    return (
      <div style={{ padding: 24, color: C.muted, fontSize: 13 }}>
        Loading...
      </div>
    );
  }

  if (!loggedIn) {
    return (
      <div style={{ padding: 24, color: C.muted, fontSize: 13 }}>
        Please log in to view GEX Intelligence.
      </div>
    );
  }

  const tabs = [
    { key: "overview", label: "Overview" },
    { key: "history", label: "Historical GEX" },
    { key: "snapshots", label: "Captured Snapshots" },
    { key: "regime", label: "Regime" },
    { key: "walls", label: "Gamma Walls" },
    { key: "flip", label: "Gamma Flip" },
    { key: "quality", label: "Data Quality" },
  ];

  return (
    <div style={{ padding: isMobile ? 12 : 20 }}>
      {/* Header */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginBottom: 16,
          flexWrap: "wrap",
          gap: 8,
        }}
      >
        <h1
          style={{
            fontSize: 18,
            fontWeight: 800,
            color: C.text,
            margin: 0,
            letterSpacing: 0.3,
          }}
        >
          GEX INTELLIGENCE
        </h1>
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          {failedEndpointCount > 0 && (
            <div
              data-testid="gex-failure-indicator"
              style={{
                fontSize: 9,
                fontWeight: 700,
                padding: "2px 8px",
                borderRadius: 4,
                background: allEndpointsFailed ? "rgba(239,68,68,0.15)" : "rgba(201,161,90,0.15)",
                color: allEndpointsFailed ? C.red : C.gold,
                letterSpacing: 0.5,
              }}
            >
              {failureLabel}
            </div>
          )}
          <div
            data-testid="gex-freshness"
            style={{
              fontSize: 9,
              fontWeight: 700,
              padding: "2px 8px",
              borderRadius: 4,
              background: dataFreshness.color === C.green ? "rgba(34,197,94,0.15)" :
                          dataFreshness.color === C.gold ? "rgba(201,161,90,0.15)" :
                          dataFreshness.color === C.red ? "rgba(239,68,68,0.15)" : "transparent",
              color: dataFreshness.color,
              letterSpacing: 0.5,
            }}
          >
            {dataFreshness.label}
          </div>
          <div style={{ fontSize: 11, color: C.faint }}>
            Market-structure analytics · Not trading signals
          </div>
        </div>
      </div>

      {/* Tabs */}
      <div
        style={{
          display: "flex",
          gap: 6,
          marginBottom: 16,
          flexWrap: "wrap",
        }}
      >
        {tabs.map((tab) => (
          <button
            key={tab.key}
            onClick={() => setActiveTab(tab.key)}
            style={{
              fontSize: 11,
              padding: "5px 12px",
              borderRadius: 5,
              border: `1px solid ${activeTab === tab.key ? C.gold : C.border}`,
              background:
                activeTab === tab.key ? "rgba(201,161,90,0.1)" : "transparent",
              color: activeTab === tab.key ? C.gold : C.muted,
              cursor: "pointer",
              fontWeight: 600,
            }}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {/* Content */}
      {loading ? (
        <div
          style={{
            ...AppPanel,
            padding: 40,
            textAlign: "center",
            color: C.muted,
            fontSize: 13,
          }}
        >
          Loading GEX data...
        </div>
      ) : (
        <>
          {activeTab === "overview" && (
            <OverviewTab
              history={history}
              regime={regime}
              flip={flip}
              walls={walls}
              quality={quality}
              errors={errors}
              isMobile={isMobile}
              lastFetchTime={lastFetchTime}
            />
          )}
          {activeTab === "history" && (
            <HistoryTab history={history} error={errors.history} isMobile={isMobile} />
          )}
          {activeTab === "snapshots" && (
            <SnapshotsTab isMobile={isMobile} />
          )}
          {activeTab === "regime" && (
            <RegimeTab regime={regime} error={errors.regime} isMobile={isMobile} />
          )}
          {activeTab === "walls" && (
            <WallsTab walls={walls} error={errors.walls} isMobile={isMobile} />
          )}
          {activeTab === "flip" && (
            <FlipTab flip={flip} error={errors.flip} isMobile={isMobile} />
          )}
          {activeTab === "quality" && (
            <QualityTab quality={quality} error={errors.quality} isMobile={isMobile} />
          )}
        </>
      )}
    </div>
  );
}

/* ── Overview Tab ─────────────────────────────────────────────────── */

function OverviewTab({ history, regime, flip, walls, quality, errors, isMobile, lastFetchTime }) {
  const latestTimestamp = history?.timestamps?.length
    ? history.timestamps[history.timestamps.length - 1]
    : null;

  const latestRegime = regime?.regimes?.length
    ? regime.regimes[regime.regimes.length - 1]
    : null;

  const latestFlip = flip?.flips?.length
    ? flip.flips[flip.flips.length - 1]
    : null;

  const latestWalls = walls?.walls?.length
    ? walls.walls[walls.walls.length - 1]
    : null;

  const regimeColor = (r) => {
    if (r === "POSITIVE_GAMMA") return C.green;
    if (r === "NEGATIVE_GAMMA") return C.red;
    return C.muted;
  };

  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: isMobile ? "1fr" : "1fr 1fr",
        gap: 12,
      }}
    >
      {/* Net GEX Card */}
      <div style={AppPanel}>
        <div style={SectionTitle}>NET GEX</div>
        <div style={{ fontSize: 28, fontWeight: 800, color: C.text, marginBottom: 4 }}>
          {latestTimestamp ? fmtGex(latestTimestamp.netGex) : "—"}
        </div>
        <div style={{ fontSize: 11, color: C.faint }}>
          {latestTimestamp
            ? `${fmtIN(latestTimestamp.instrumentCount)} instruments · ${fmtIN(latestTimestamp.strikeCount)} strikes`
            : "No data"}
        </div>
        {latestTimestamp && (
          <div style={{ fontSize: 10, color: C.faint, marginTop: 4 }}>
            Spot: {fmtIN(latestTimestamp.spot, 2)}
          </div>
        )}
      </div>

      {/* Regime Card */}
      <div style={AppPanel}>
        <div style={SectionTitle}>GAMMA REGIME</div>
        <div
          style={{
            fontSize: 18,
            fontWeight: 800,
            color: latestRegime ? regimeColor(latestRegime.regime) : C.muted,
            marginBottom: 4,
          }}
        >
          {latestRegime ? latestRegime.regime.replace(/_/g, " ") : "—"}
        </div>
        {latestRegime?.regimeTransition && (
          <div style={{ fontSize: 11, color: C.faint }}>
            Transition: {latestRegime.regimeTransition}
          </div>
        )}
        {latestRegime && (
          <div style={{ fontSize: 10, color: C.faint, marginTop: 4 }}>
            Net GEX: {fmtGex(latestRegime.netGex)}
          </div>
        )}
      </div>

      {/* Gamma Flip Card */}
      <div style={AppPanel}>
        <div style={SectionTitle}>GAMMA FLIP</div>
        <div style={{ fontSize: 18, fontWeight: 800, color: C.gold, marginBottom: 4 }}>
          {latestFlip?.flipStrike ? fmtIN(latestFlip.flipStrike) : "—"}
        </div>
        {latestFlip && (
          <>
            <div style={{ fontSize: 11, color: C.faint }}>
              Status: {latestFlip.status}
            </div>
            {latestFlip.flipConfidence != null && (
              <div style={{ fontSize: 10, color: C.faint, marginTop: 4 }}>
                Confidence: {(latestFlip.flipConfidence * 100).toFixed(0)}%
              </div>
            )}
          </>
        )}
      </div>

      {/* Walls Summary Card */}
      <div style={AppPanel}>
        <div style={SectionTitle}>GAMMA WALLS</div>
        {latestWalls ? (
          <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
            {latestWalls.strongestPositive && (
              <div style={{ fontSize: 12 }}>
                <span style={{ color: C.green, fontWeight: 700 }}>CALL WALL</span>{" "}
                <span style={{ color: C.text }}>{fmtIN(latestWalls.strongestPositive.strike)}</span>
                <span style={{ color: C.faint, fontSize: 10, marginLeft: 6 }}>
                  {fmtGex(latestWalls.strongestPositive.gex)}
                </span>
              </div>
            )}
            {latestWalls.strongestNegative && (
              <div style={{ fontSize: 12 }}>
                <span style={{ color: C.red, fontWeight: 700 }}>PUT WALL</span>{" "}
                <span style={{ color: C.text }}>{fmtIN(latestWalls.strongestNegative.strike)}</span>
                <span style={{ color: C.faint, fontSize: 10, marginLeft: 6 }}>
                  {fmtGex(latestWalls.strongestNegative.gex)}
                </span>
              </div>
            )}
          </div>
        ) : (
          <div style={{ fontSize: 12, color: C.muted }}>No wall data</div>
        )}
      </div>

      {/* Data Quality Card */}
      <div style={{ ...AppPanel, gridColumn: isMobile ? "auto" : "1 / -1" }}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <div style={SectionTitle}>DATA QUALITY</div>
          {lastFetchTime && (
            <div style={{ fontSize: 9, color: C.faint }}>
              Last updated: {new Date(lastFetchTime).toLocaleTimeString()}
            </div>
          )}
        </div>
        <GexDataQualityPanel quality={quality} compact />
      </div>
    </div>
  );
}

/* ── History Tab ──────────────────────────────────────────────────── */

function HistoryTab({ history, error, isMobile }) {
  if (error) {
    return <ErrorState message={error} />;
  }
  if (!history?.timestamps?.length) {
    return <EmptyState message="No historical GEX data available." />;
  }
  return <GexHistoryChart data={history} isMobile={isMobile} />;
}

/* ── Captured Snapshots Tab ───────────────────────────────────────── */

function SnapshotsTab({ isMobile }) {
  // Self-contained: fetches owner-scoped GET /gex/snapshots for the
  // selected symbol.  Discrete captures — never merged with Historical GEX.
  return <GexCapturedSnapshotsPanel isMobile={isMobile} />;
}

/* ── Regime Tab ───────────────────────────────────────────────────── */

function RegimeTab({ regime, error, isMobile }) {
  if (error) {
    return <ErrorState message={error} />;
  }
  if (!regime?.regimes?.length) {
    return <EmptyState message="No regime data available." />;
  }
  return <GexRegimeTimeline data={regime} isMobile={isMobile} />;
}

/* ── Walls Tab ────────────────────────────────────────────────────── */

function WallsTab({ walls, error, isMobile }) {
  if (error) {
    return <ErrorState message={error} />;
  }
  if (!walls?.walls?.length) {
    return <EmptyState message="No wall data available." />;
  }
  return <GexWallTracker data={walls} isMobile={isMobile} />;
}

/* ── Flip Tab ─────────────────────────────────────────────────────── */

function FlipTab({ flip, error, isMobile }) {
  if (error) {
    return <ErrorState message={error} />;
  }
  if (!flip?.flips?.length) {
    return <EmptyState message="No flip data available." />;
  }
  return <GexFlipPanel data={flip} isMobile={isMobile} />;
}

/* ── Quality Tab ──────────────────────────────────────────────────── */

function QualityTab({ quality, error, isMobile }) {
  if (error) {
    return <ErrorState message={error} />;
  }
  if (!quality) {
    return <EmptyState message="No data quality information available." />;
  }
  return <GexDataQualityPanel quality={quality} />;
}

/* ── Shared helpers ───────────────────────────────────────────────── */

function EmptyState({ message }) {
  return (
    <div style={{ ...AppPanel, padding: 40, textAlign: "center" }}>
      <div style={{ fontSize: 13, color: C.muted }}>{message}</div>
    </div>
  );
}

function ErrorState({ message }) {
  return (
    <div style={{ ...AppPanel, padding: 40, textAlign: "center" }}>
      <div style={{ fontSize: 13, color: C.red, marginBottom: 8 }}>
        Unable to load GEX data
      </div>
      <div style={{ fontSize: 11, color: C.faint }}>{message}</div>
    </div>
  );
}
