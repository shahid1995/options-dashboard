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
import { useEffect, useState, useMemo } from "react";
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
import PageHeader from "@/components/app/PageHeader";
import { StatusPill } from "@/components/app/StatusPill";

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

  // Data freshness indicator
  const dataFreshness = useMemo(() => {
    if (!lastFetchTime) return { label: "NO DATA", color: C.faint };
    const ageSec = (Date.now() - lastFetchTime) / 1000;
    // These labels describe when the CLIENT last fetched the GEX endpoints.
    // They are not a claim that the underlying GEX series is a live feed, so the
    // freshest band reads "JUST FETCHED" rather than "LIVE".
    if (ageSec < 30) return { label: "JUST FETCHED", color: C.green };
    if (ageSec < 120) return { label: `UPDATED ${Math.floor(ageSec)}s AGO`, color: C.gold };
    return { label: `STALE (${Math.floor(ageSec)}s)`, color: C.red };
  }, [lastFetchTime]);

  // Check auth
  useEffect(() => {
    import("@/lib/api").then(({ getStatus }) =>
      getStatus()
        .then((s) => setLoggedIn(s.logged_in))
        .catch(() => setLoggedIn(false))
    );
  }, []);

  // Fetch all GEX data.
  //
  // The 60s auto-refresh is owned by this effect, not by `fetchData`: previously
  // the interval was created inside the fetch function and its cleanup was
  // never registered, so every refresh stacked another live timer. Now there is
  // exactly one interval per mounted, signed-in page, and it is cleared on
  // unmount. No extra polling loop is added.
  useEffect(() => {
    if (!loggedIn) return;
    let cancelled = false;
    setLoading(true);
    setErrors({});

    const fetchData = async () => {
      const results = {};
      const fetches = [
        ["history", () => getGexHistory({ limit: 500 })],
        ["regime", () => getGexRegime({ limit: 500 })],
        ["flip", () => getGexFlip({ limit: 200 })],
        ["walls", () => getGexWalls({ limit: 200, top_n: 5 })],
        ["quality", () => getGexDataQuality()],
      ];

      for (const [key, fn] of fetches) {
        try {
          results[key] = await fn();
        } catch (e) {
          if (isAuthError(e)) {
            if (!cancelled) setLoggedIn(false);
            return;
          }
          results[key] = null;
          if (!cancelled) setErrors((prev) => ({ ...prev, [key]: e.message }));
        }
      }

      if (cancelled) return;
      setHistory(results.history || null);
      setRegime(results.regime || null);
      setFlip(results.flip || null);
      setWalls(results.walls || null);
      setQuality(results.quality || null);
      setLastFetchTime(Date.now());
      setLoading(false);
    };

    fetchData();

    const refreshTimer = setInterval(() => {
      // fetchData handles its own per-endpoint errors; the returned promise is
      // explicitly ignored here so a slow refresh can never reject unhandled.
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

  // Freshness pill tone matches the freshness band. This label describes when the
  // client last fetched; it is NOT a claim that the underlying GEX is live.
  const freshnessTone =
    dataFreshness.color === C.green ? "positive" : dataFreshness.color === C.gold ? "gold" : dataFreshness.color === C.red ? "negative" : "neutral";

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
    <div>
      <PageHeader
        eyebrow="Market intelligence"
        title="GEX Intelligence"
        purpose="Gamma-exposure structure and the provenance of each observation. Market-structure analytics, not trading signals."
        isMobile={isMobile}
        actions={
          <>
            <StatusPill tone={freshnessTone} label={dataFreshness.label} title="Freshness of the last GEX fetch (client clock)" />
            <span style={{ fontSize: 11.5, color: C.faint, alignSelf: "center" }}>
              raw_gex = γ × OI × spot² × 0.01 · CE +, PE −
            </span>
          </>
        }
      />

      {/* Tabs */}
      <div
        role="tablist"
        aria-label="GEX Intelligence views"
        style={{
          display: "flex",
          gap: 6,
          marginBottom: 16,
          flexWrap: "wrap",
          borderBottom: `1px solid ${C.border}`,
        }}
      >
        {tabs.map((tab) => (
          <button
            key={tab.key}
            role="tab"
            type="button"
            aria-selected={activeTab === tab.key}
            onClick={() => setActiveTab(tab.key)}
            style={{
              fontSize: 12.5,
              padding: "8px 13px",
              border: "none",
              borderBottom: `2px solid ${activeTab === tab.key ? C.gold : "transparent"}`,
              background: "transparent",
              color: activeTab === tab.key ? C.gold : C.muted,
              cursor: "pointer",
              fontWeight: activeTab === tab.key ? 700 : 500,
              fontFamily: "inherit",
              borderRadius: "6px 6px 0 0",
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
