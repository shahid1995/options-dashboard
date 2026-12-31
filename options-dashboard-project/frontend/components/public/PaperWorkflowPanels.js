// =============================================================================
// PaperWorkflowPanels — Homepage Paper Execution tab panels (DECIDE → REVIEW)
// =============================================================================
// Extracted from app/(public)/page.js so each tab panel can be rendered and
// tested directly. WorkflowTabs renders the single "Illustrative data" pill
// for every tab, so these panels intentionally omit it.
"use client";
import React from "react";
import { COLOR, TYPE, SPACE, RADIUS } from "@/components/public/tokens";
import { STRATEGY_SCENARIO } from "./landingScenarios";

export function PaperDecision() {
  const s = STRATEGY_SCENARIO;
  return (
    <div>
      <h4 style={{ margin: 0, marginBottom: SPACE.comp, color: COLOR.textPrimary }}>DECIDE</h4>
      <div style={{ display: "grid", gridTemplateColumns: "1.25fr 0.75fr", gap: SPACE.comp, marginBottom: SPACE.compLg }}>
        <div>
          <div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint }}>STRATEGY</div>
          <div style={{ fontSize: TYPE.data.size, fontWeight: 700, color: COLOR.strategy, fontFamily: TYPE.fontData }}>{s.strategy.name}</div>
          <div style={{ fontSize: "0.75rem", color: COLOR.textMuted, marginTop: SPACE.xs }}>{s.strategy.legs.map((leg) => `${leg.action === "BUY" ? "Buy" : "Sell"} ${leg.strike} ${leg.type}`).join(" · ")}</div>
        </div>
        <div>
          <div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint }}>SPOT</div>
          <div style={{ fontSize: TYPE.data.size, fontWeight: 700, color: COLOR.textPrimary, fontFamily: TYPE.fontData }}>{s.spot}</div>
        </div>
      </div>
      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: SPACE.comp }}>
        <div style={{ paddingTop: SPACE.small, borderTop: `1px solid ${COLOR.borderSubtle}` }}>
          <div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint }}>MAX LOSS</div>
          <div style={{ marginTop: SPACE.xs, fontSize: TYPE.data.size, fontWeight: 700, color: COLOR.negative, fontFamily: TYPE.fontData }}>{s.strategy.maxLoss}</div>
        </div>
        <div style={{ paddingTop: SPACE.small, borderTop: `1px solid ${COLOR.borderSubtle}` }}>
          <div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint }}>REWARD / RISK</div>
          <div style={{ marginTop: SPACE.xs, fontSize: TYPE.data.size, fontWeight: 700, color: COLOR.strategy, fontFamily: TYPE.fontData }}>{s.strategy.rewardRisk}</div>
        </div>
      </div>
    </div>
  );
}

export function PaperSimulation() {
  const { paper } = STRATEGY_SCENARIO;
  const rows = [
    ["Order Status", paper.orderStatus],
    ["Entry", `${paper.entry} pts`],
    ["Quantity", paper.quantity],
    ["Environment", paper.environment],
  ];
  return (
    <div>
      <h4 style={{ margin: 0, marginBottom: SPACE.comp, color: COLOR.textPrimary }}>EXECUTE</h4>
      <div style={{ display: "flex", flexDirection: "column", gap: SPACE.small, marginBottom: SPACE.compLg }}>
        {rows.map(([label, value]) => (
          <div key={label} style={{ display: "flex", justifyContent: "space-between", padding: `${SPACE.small} ${SPACE.comp}`, background: COLOR.baseElevated, borderRadius: RADIUS.sm }}>
            <span style={{ color: COLOR.textMuted }}>{label}</span>
            <span style={{ fontFamily: TYPE.fontData, fontWeight: 700, color: value === "FILLED" ? COLOR.strategy : COLOR.textPrimary }}>{value}</span>
          </div>
        ))}
      </div>
      <div style={{ paddingTop: SPACE.small, borderTop: `1px solid ${COLOR.borderSubtle}`, fontSize: TYPE.caption.size, color: COLOR.textMuted }}>SIMULATED EXECUTION · NO REAL BROKER ORDER</div>
    </div>
  );
}

export function PaperPosition() {
  const { paper } = STRATEGY_SCENARIO;
  const pnlColor = paper.unrealizedPnl.startsWith("-") ? COLOR.negative : COLOR.positive;
  return (
    <div>
      <h4 style={{ margin: 0, marginBottom: SPACE.comp, color: COLOR.textPrimary }}>MANAGE</h4>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: SPACE.comp, marginBottom: SPACE.compLg }}>
        <div><div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint }}>ENTRY</div><div style={{ fontSize: TYPE.data.size, fontWeight: 700, color: COLOR.textPrimary, fontFamily: TYPE.fontData }}>{paper.entry}</div></div>
        <div><div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint }}>CURRENT</div><div style={{ fontSize: TYPE.data.size, fontWeight: 700, color: COLOR.textPrimary, fontFamily: TYPE.fontData }}>{paper.current}</div></div>
        <div><div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint }}>UNREALIZED P&amp;L</div><div style={{ fontSize: TYPE.data.size, fontWeight: 700, color: pnlColor, fontFamily: TYPE.fontData }}>{paper.unrealizedPnl}</div></div>
      </div>
      <div style={{ display: "flex", gap: SPACE.small, flexWrap: "wrap" }}>
        {["HOLD", "EXIT", "REVIEW"].map((action) => (
          <span key={action} style={{ padding: `${SPACE.xs} ${SPACE.small}`, border: `1px solid ${COLOR.borderSubtle}`, borderRadius: RADIUS.sm, color: action === "EXIT" ? COLOR.strategy : COLOR.textSecondary, fontFamily: TYPE.fontData, fontSize: TYPE.caption.size, letterSpacing: "0.04em" }}>{action}</span>
        ))}
      </div>
    </div>
  );
}

export function PaperReview() {
  const { paper } = STRATEGY_SCENARIO;
  const outcomeColor = paper.result === "POSITIVE" ? COLOR.positive : COLOR.negative;
  return (
    <div>
      <h4 style={{ margin: 0, marginBottom: SPACE.comp, color: COLOR.textPrimary }}>REVIEW</h4>
      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: SPACE.comp, marginBottom: SPACE.compLg }}>
        <div><div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint }}>OUTCOME</div><div style={{ fontSize: TYPE.data.size, fontWeight: 700, color: outcomeColor, fontFamily: TYPE.fontData }}>{paper.outcome}</div></div>
        <div><div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint }}>RESULT</div><div style={{ fontSize: TYPE.data.size, fontWeight: 700, color: COLOR.textPrimary, fontFamily: TYPE.fontData }}>{paper.result}</div></div>
      </div>
      <div style={{ paddingTop: SPACE.small, borderTop: `1px solid ${COLOR.borderSubtle}`, color: COLOR.textMuted, fontSize: "0.75rem", lineHeight: 1.6 }}>Record the thesis, market context, execution result and what changed before the next decision.</div>
    </div>
  );
}
