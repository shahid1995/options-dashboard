// =============================================================================
// PaperWorkflowPanels — direct coverage for the homepage paper-trading tabs
// =============================================================================
import { describe, it, expect } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  PaperDecision,
  PaperSimulation,
  PaperPosition,
  PaperReview,
} from "./PaperWorkflowPanels";
import { STRATEGY_SCENARIO } from "./landingScenarios";

const render = (Component) => renderToStaticMarkup(React.createElement(Component));

describe("PaperWorkflowPanels", () => {
  it("PaperDecision shows the strategy and its defined risk", () => {
    const html = render(PaperDecision);
    expect(html).toContain("DECIDE");
    expect(html).toContain(STRATEGY_SCENARIO.strategy.name);
    expect(html).toContain("BULL CALL SPREAD");
    expect(html).toContain("Buy 25,450 CE · Sell 25,550 CE");
    expect(html).toContain("SPOT");
    expect(html).toContain(STRATEGY_SCENARIO.spot);
    expect(html).toContain("MAX LOSS");
    expect(html).toContain(STRATEGY_SCENARIO.strategy.maxLoss);
    expect(html).toContain("REWARD / RISK");
    expect(html).toContain(STRATEGY_SCENARIO.strategy.rewardRisk);
  });

  it("PaperSimulation shows a paper-filled order with the no-real-broker guardrail", () => {
    const html = render(PaperSimulation);
    expect(html).toContain("EXECUTE");
    const { paper } = STRATEGY_SCENARIO;
    expect(html).toContain("Order Status");
    expect(html).toContain(paper.orderStatus);
    expect(html).toContain("Entry");
    expect(html).toContain(`${paper.entry} pts`);
    expect(html).toContain("Quantity");
    expect(html).toContain(paper.quantity);
    expect(html).toContain("Environment");
    expect(html).toContain(paper.environment);
    expect(html).toContain("SIMULATED EXECUTION · NO REAL BROKER ORDER");
  });

  it("PaperPosition shows entry, current value, unrealized P&L and actions", () => {
    const html = render(PaperPosition);
    const { paper } = STRATEGY_SCENARIO;
    expect(html).toContain("MANAGE");
    expect(html).toContain("ENTRY");
    expect(html).toContain(paper.entry);
    expect(html).toContain("CURRENT");
    expect(html).toContain(paper.current);
    expect(html).toContain("UNREALIZED P&amp;L");
    expect(html).toContain(paper.unrealizedPnl);
    for (const action of ["HOLD", "EXIT", "REVIEW"]) {
      expect(html).toContain(action);
    }
  });

  it("PaperReview shows the outcome, result and review prompt", () => {
    const html = render(PaperReview);
    const { paper } = STRATEGY_SCENARIO;
    expect(html).toContain("REVIEW");
    expect(html).toContain("OUTCOME");
    expect(html).toContain(paper.outcome);
    expect(html).toContain("RESULT");
    expect(html).toContain(paper.result);
    expect(html).toContain("Record the thesis, market context, execution result and what changed before the next decision.");
  });

  it("renders no Illustrative-data pill inside any panel (WorkflowTabs owns the single pill)", () => {
    for (const Panel of [PaperDecision, PaperSimulation, PaperPosition, PaperReview]) {
      const html = render(Panel);
      expect(html).not.toContain("Illustrative data");
      expect(html).not.toContain("Demo Data");
    }
  });
});
