import { describe, it, expect, vi } from "vitest";
import { missingFrom, presentFrom, renderPublic } from "@/test/publicPageTestUtils";

vi.mock("@/lib/ui", async () => (await import("@/test/publicPageTestUtils")).libUiMock());
vi.mock("next/navigation", async () => {
  const { navigationMock } = await import("@/test/publicPageTestUtils");
  return navigationMock({ pathname: true });
});

import HomePage from "./page";
import WorkflowTabs from "@/components/public/WorkflowTabs";
import { derivePayoffGeometry } from "@/components/public/PayoffChart";
import { derivePayoff } from "@/components/public/landingPayoff";
import { STRATEGY_SCENARIO } from "@/components/public/landingScenarios";
import { COLOR } from "@/components/public/tokens";

const STRATEGY_STEPS = [
  { id: "market", number: "01", label: "MARKET VIEW", sublabel: "Understand the environment" },
  { id: "strategy", number: "02", label: "STRATEGY", sublabel: "Choose the structure" },
  { id: "payoff", number: "03", label: "PAYOFF", sublabel: "See how it behaves" },
  { id: "risk", number: "04", label: "RISK", sublabel: "Know the boundaries" },
];

const renderPanel = (defaultStep) =>
  renderPublic(WorkflowTabs, { steps: STRATEGY_STEPS, defaultStep, ariaLabel: "Strategy Lab" });
const renderPage = () => renderPublic(HomePage);

describe("Context to Strategy Workflow", () => {
  it("contains four workflow stages", () => {
    expect(missingFrom(renderPage(), ["MARKET VIEW", "STRATEGY", "PAYOFF", "RISK"])).toEqual([]);
  });

  it("renders the strategy MARKET VIEW from the bullish scenario, not the old balanced snapshot", () => {
    const s = STRATEGY_SCENARIO;
    const html = renderPage();
    expect(missingFrom(html, [
      "NIFTY SPOT",
      s.spot, s.regime, "BULLISH", s.pcr, s.atmIv, s.callOi, s.putOi, s.gex, s.gammaFlip, s.indiaVix, s.read,
    ])).toEqual([]);
    // The old shared "BALANCED" snapshot is gone from the strategy workflow.
    expect(presentFrom(html, [
      "Neutral structure with moderate volatility",
      "Positive gamma with spot above the gamma flip suggests a relatively contained structure",
    ])).toEqual([]);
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
    expect(missingFrom(html, [
      "STRUCTURE",
      strategy.name,
      "BUY",
      "SELL",
      "25,450",
      "25,550",
      strategy.debit,
      strategy.width,
      strategy.maxProfit,
      strategy.maxLoss,
      strategy.rewardRisk,
      "55 ÷ 45 =",
      ...strategy.fit,
    ])).toEqual([]);
    // A bearish strategy would contradict the bullish market panel.
    expect(presentFrom(html, "IRON CONDOR")).toEqual([]);
  });

  it("renders a capped payoff with one straight rising segment (PAYOFF tab)", () => {
    const html = renderPanel("payoff");
    const geometry = derivePayoffGeometry(derivePayoff());
    expect(missingFrom(html, [
      "ILLUSTRATIVE EXPIRY PAYOFF · BULL CALL SPREAD",
      // Loss leg flat below the long strike, then one linear rise to breakeven…
      geometry.lossStroke,
      // …then one straight rising segment capped above the short strike.
      geometry.profitStroke,
      `stroke="${COLOR.negative}"`,
      `stroke="${COLOR.positive}"`,
      `stroke="${COLOR.strategy}"`,
      "MAX PROFIT · CAPPED",
    ])).toEqual([]);
    expect(presentFrom(html, ['fill={COLOR.negative}', "M160 170 L440 70"])).toEqual([]);
    // The chart is derived from scenario values, not fixed coordinates.
    expect(html).not.toContain("M48 170 L160 170 L286 125");
    expect(html).not.toContain("M286 125 L440 70 L590 70");
  });

  it("keeps the RISK tab consistent with the payoff math", () => {
    const html = renderPanel("risk");
    expect(missingFrom(html, [
      "DECISION BOUNDARIES",
      "POSITION GREEKS",
      "-45 pts",
      "+55 pts",
      "25,495",
      "1 : 1.22",
      "55 points of upside are targeted against 45 points of defined risk.",
      ...STRATEGY_SCENARIO.greeks.map((g) => g.value),
    ])).toEqual([]);
  });

  it("renders every strategy tab with a single Illustrative data pill", () => {
    for (const step of ["market", "strategy", "payoff", "risk"]) {
      const html = renderPanel(step);
      const count = html.split('title="Illustrative data only — not live market data"').length - 1;
      expect(count).toBe(1);
      expect(presentFrom(html, "Demo Data")).toEqual([]);
    }
  });

  it("renders Risk First around the same defined-risk bull call spread", () => {
    const html = renderPage();
    expect(missingFrom(html, [
      "RISK FIRST",
      "ILLUSTRATIVE EXPIRY PAYOFF · BULL CALL SPREAD",
      "RISK BOUNDARIES",
      "REWARD / RISK",
      "1.22 : 1",
      "-45 pts",
      "+55 pts",
      "25,495",
      "Below 25,450",
      "Above 25,550",
      "25,450 → 25,550",
      "WHAT THIS MEANS",
    ])).toEqual([]);
    expect(presentFrom(html, ["₹3,250", "-₹9,750", "25,250 / 25,750"])).toEqual([]);
  });

  it("renders Paper Execution as a decision-to-review workflow", () => {
    const html = renderPage();
    expect(missingFrom(html, [
      "PAPER EXECUTION",
      "DECIDE",
      "EXECUTE",
      "MANAGE",
      "REVIEW",
      "BULL CALL SPREAD",
      "Buy 25,450 CE · Sell 25,550 CE",
      // Every tabpanel stays mounted so each tab's aria-controls always
      // resolves; the inactive EXECUTE panel is hidden until selected.
      'id="tab-execution"',
      'aria-controls="tabpanel-execution"',
      'id="tabpanel-execution"',
    ])).toEqual([]);
    expect(html).toMatch(/<div[^>]*role="tabpanel"[^>]*id="tabpanel-execution"[^>]*hidden/);
  });

  it("preserves the homepage strategy CTA and illustrative-data semantics", () => {
    expect(missingFrom(renderPage(), [
      "/strategy-lab",
      "Open Strategy Lab",
      'title="Illustrative data only — not live market data"',
      "not live market data",
    ])).toEqual([]);
  });

  it("retains accessible tab semantics", () => {
    expect(missingFrom(renderPage(), ['role="tab"', 'role="tablist"', 'role="tabpanel"'])).toEqual([]);
  });
});
