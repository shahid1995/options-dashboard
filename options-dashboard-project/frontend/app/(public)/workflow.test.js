import { describe, it, expect, vi } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("@/lib/ui", () => ({
  useIsMobile: () => false,
  usePathname: () => "/",
  C: {},
  SYMBOLS: [],
  LOT_SIZES: {},
  fmtIN: (n) => (n != null ? String(n) : "-"),
}));

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useSearchParams: () => ({ get: () => null }),
}));

import HomePage from "./page";
import WorkflowTabs from "@/components/public/WorkflowTabs";
import { STRATEGY_SCENARIO } from "@/components/public/landingScenarios";
import { COLOR } from "@/components/public/tokens";

const STRATEGY_STEPS = [
  { id: "market", number: "01", label: "MARKET VIEW", sublabel: "Understand the environment" },
  { id: "strategy", number: "02", label: "STRATEGY", sublabel: "Choose the structure" },
  { id: "payoff", number: "03", label: "PAYOFF", sublabel: "See how it behaves" },
  { id: "risk", number: "04", label: "RISK", sublabel: "Know the boundaries" },
];

const renderPanel = (defaultStep) =>
  renderToStaticMarkup(
    React.createElement(WorkflowTabs, {
      steps: STRATEGY_STEPS,
      defaultStep,
      ariaLabel: "Strategy Lab",
    })
  );

describe("Context to Strategy Workflow", () => {
  const renderPage = () => renderToStaticMarkup(React.createElement(HomePage));

  it("contains four workflow stages", () => {
    const html = renderPage();
    expect(html).toContain("MARKET VIEW");
    expect(html).toContain("STRATEGY");
    expect(html).toContain("PAYOFF");
    expect(html).toContain("RISK");
  });

  it("renders the strategy MARKET VIEW from the bullish scenario, not the old balanced snapshot", () => {
    const html = renderPage();
    const s = STRATEGY_SCENARIO;
    expect(html).toContain("NIFTY SPOT");
    expect(html).toContain(s.spot);
    expect(html).toContain("BULLISH");
    expect(html).toContain(s.pcr);
    expect(html).toContain(s.atmIv);
    expect(html).toContain(s.callOi);
    expect(html).toContain(s.putOi);
    expect(html).toContain(s.gex);
    expect(html).toContain(s.gammaFlip);
    expect(html).toContain(s.indiaVix);
    expect(html).toContain(s.read);
    // The old shared "BALANCED" snapshot is gone from the strategy workflow.
    expect(html).not.toContain("Neutral structure with moderate volatility");
    expect(html).not.toContain("Positive gamma with spot above the gamma flip suggests a relatively contained structure");
  });

  it("labels every strategy MARKET VIEW metric explicitly", () => {
    const html = renderPage();
    for (const label of [
      "NIFTY SPOT",
      "MARKET STATE",
      "PCR",
      "ATM IV",
      "CALL OI",
      "PUT OI",
      "GEX",
      "GAMMA FLIP",
      "INDIA VIX",
      "VOL REGIME",
      "MARKET READ",
    ]) {
      expect(html, `missing strategy metric label: ${label}`).toContain(label);
    }
  });

  it("renders the STRATEGY panel around the same bullish structure", () => {
    const html = renderPanel("strategy");
    const { strategy } = STRATEGY_SCENARIO;
    expect(html).toContain("STRUCTURE");
    expect(html).toContain(strategy.name);
    expect(html).toContain("BUY");
    expect(html).toContain("SELL");
    expect(html).toContain("25,450");
    expect(html).toContain("25,550");
    expect(html).toContain(strategy.debit);
    expect(html).toContain(strategy.width);
    expect(html).toContain(strategy.maxProfit);
    expect(html).toContain(strategy.maxLoss);
    expect(html).toContain(strategy.rewardRisk);
    expect(html).toContain("55 ÷ 45 =");
    for (const chip of strategy.fit) expect(html).toContain(chip);
    // A bearish strategy would contradict the bullish market panel.
    expect(html).not.toContain("IRON CONDOR");
  });

  it("renders a capped payoff with one straight rising segment (PAYOFF tab)", () => {
    const html = renderPanel("payoff");
    expect(html).toContain("ILLUSTRATIVE EXPIRY PAYOFF · BULL CALL SPREAD");
    // Loss leg flat below the long strike, then one linear rise to breakeven…
    expect(html).toContain("M48 170 L160 170 L286 125");
    // …then one straight rising segment capped above the short strike.
    expect(html).toContain("M286 125 L440 70 L590 70");
    expect(html).toContain("L440 70 L590 70");
    expect(html).toContain(`stroke="${COLOR.negative}"`);
    expect(html).toContain(`stroke="${COLOR.positive}"`);
    expect(html).toContain(`stroke="${COLOR.strategy}"`);
    expect(html).toContain("MAX PROFIT · CAPPED");
    expect(html).not.toContain('fill={COLOR.negative}');
    expect(html).not.toContain("M160 170 L440 70");
  });

  it("keeps the RISK tab consistent with the payoff math", () => {
    const html = renderPanel("risk");
    expect(html).toContain("DECISION BOUNDARIES");
    expect(html).toContain("POSITION GREEKS");
    expect(html).toContain("-45 pts");
    expect(html).toContain("+55 pts");
    expect(html).toContain("25,495");
    expect(html).toContain("1 : 1.22");
    expect(html).toContain("55 points of upside are targeted against 45 points of defined risk.");
    for (const g of STRATEGY_SCENARIO.greeks) {
      expect(html).toContain(g.value);
    }
  });

  it("renders every strategy tab with a single Illustrative data pill", () => {
    for (const step of ["market", "strategy", "payoff", "risk"]) {
      const html = renderPanel(step);
      const count = html.split(">Illustrative data</span>").length - 1;
      expect(count).toBe(1);
      expect(html).not.toContain("Demo Data");
    }
  });

  it("renders Risk First around the same defined-risk bull call spread", () => {
    const html = renderPage();
    expect(html).toContain("RISK FIRST");
    expect(html).toContain("ILLUSTRATIVE EXPIRY PAYOFF · BULL CALL SPREAD");
    expect(html).toContain("RISK BOUNDARIES");
    expect(html).toContain("REWARD / RISK");
    expect(html).toContain("1.22 : 1");
    expect(html).toContain("-45 pts");
    expect(html).toContain("+55 pts");
    expect(html).toContain("25,495");
    expect(html).toContain("Below 25,450");
    expect(html).toContain("Above 25,550");
    expect(html).toContain("25,450 → 25,550");
    expect(html).toContain("WHAT THIS MEANS");
    expect(html).not.toContain("₹3,250");
    expect(html).not.toContain("-₹9,750");
    expect(html).not.toContain("25,250 / 25,750");
  });

  it("renders Paper Execution as a decision-to-review workflow", () => {
    const html = renderPage();
    expect(html).toContain("PAPER EXECUTION");
    expect(html).toContain("DECIDE");
    expect(html).toContain("EXECUTE");
    expect(html).toContain("MANAGE");
    expect(html).toContain("REVIEW");
    expect(html).toContain("BULL CALL SPREAD");
    expect(html).toContain("Buy 25,450 CE · Sell 25,550 CE");
    // The EXECUTE tab exists as an accessible tab; its fill status is not
    // shown until selected, so the default render stays on DECIDE.
    expect(html).toContain('id="tab-execution"');
    expect(html).toContain('aria-controls="tabpanel-execution"');
    expect(html).not.toContain("Order Status");
    expect(html).not.toContain("FILLED");
  });

  it("preserves the homepage strategy CTA and illustrative-data semantics", () => {
    const html = renderPage();
    expect(html).toContain("/strategy-lab");
    expect(html).toContain("Open Strategy Lab");
    expect(html).toContain(">Illustrative data</span>");
    expect(html).toContain('title="Illustrative data only — not live market data"');
  });

  it("retains accessible tab semantics", () => {
    const html = renderPage();
    expect(html).toContain('role="tab"');
    expect(html).toContain('role="tablist"');
    expect(html).toContain('role="tabpanel"');
  });
});
