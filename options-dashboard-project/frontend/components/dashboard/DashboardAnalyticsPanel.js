"use client";
import { useMemo } from "react";
import { C } from "@/lib/ui";
import { buildDashboardModel } from "@/lib/dashboard/chainModel";
import { buildScenarioMatrixModel } from "@/lib/dashboard/scenarioMatrix";
import TopScenarioMatrix from "./TopScenarioMatrix";
import GreekChangePanel from "./GreekChangePanel";
import DashboardSummaryStrip from "./DashboardSummaryStrip";
import ChainAnalyticsTable from "./ChainAnalyticsTable";
import RankedBlocks from "./RankedBlocks";

export default function DashboardAnalyticsPanel({
  data,
  lastUpdated = null,
  symbol = null,
  selectedExpiry = null,
  feedError = null,
  feedMode = null,
  initialView = "oi",
  matrix = null,
  matrixLoading = false,
  matrixError = null,
  matrixSessionExpired = false,
  matrixNoBrokerToken = false,
  onRefreshMatrix = null,
}) {
  const model = useMemo(() => buildDashboardModel(data), [data]);
  const matrixModel = useMemo(() => buildScenarioMatrixModel(matrix), [matrix]);
  const hasChain = Array.isArray(data?.chain) && data.chain.length > 0;

  return (
    <section aria-label="Dashboard analytics" style={{ display: "grid", gap: 14 }}>
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 8,
        }}
      >
        <h2 style={{ fontSize: 16, margin: 0 }}>Dashboard analytics</h2>
        {symbol && <span style={{ fontSize: 11, color: C.muted }}>{symbol}</span>}
      </div>
      <TopScenarioMatrix
        model={matrixModel}
        loading={matrixLoading}
        error={matrixError}
        sessionExpired={matrixSessionExpired}
        noBrokerToken={matrixNoBrokerToken}
        onRefresh={onRefreshMatrix}
      />
      <GreekChangePanel
        symbol={symbol}
        selectedExpiry={selectedExpiry}
        selectedChain={data}
        selectedLastUpdated={lastUpdated}
        selectedError={feedError}
        selectedMode={feedMode}
      />
      {!hasChain ? (
        <div style={{ fontSize: 13, color: C.muted }}>No chain data available for this expiry.</div>
      ) : (
        <>
          <DashboardSummaryStrip model={model} lastUpdated={lastUpdated} />
          <ChainAnalyticsTable model={model} initialView={initialView} />
          <RankedBlocks model={model} />
        </>
      )}
    </section>
  );
}
