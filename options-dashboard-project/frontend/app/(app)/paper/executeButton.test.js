import { describe, it, expect } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { ReviewPanel } from "./page.js";

const here = dirname(fileURLToPath(import.meta.url));
const pageSource = readFileSync(join(here, "page.js"), "utf8");

const strategy = {
  name: "Test Strat",
  source: "template",
  legs: [{ id: 1, action: "buy", strike: 25000, type: "call", qty: 1, price: 100, hedge: false }],
};
const calc = {
  netTotal: 100,
  maxLoss: 100,
  maxLossUnlimited: false,
  maxProfit: 200,
  maxProfitUnlimited: false,
  breakevens: [25100],
  rewardRisk: 2,
  rewardRiskUnlimited: false,
  roi: 10,
  roiUnlimited: false,
};
const validStructural = { valid: true, issues: [] };
const invalidStructural = { valid: false, issues: ["bad"] };

function renderPanel({ marketStatus, orderInFlight = false, structural = validStructural, execIssues = [] }) {
  return renderToStaticMarkup(
    React.createElement(ReviewPanel, {
      strategy,
      calc,
      lotSize: 50,
      multiplier: 1,
      structural,
      execIssues,
      marketStatus,
      orderInFlight,
      onCancel: () => {},
      onExecute: () => {},
    })
  );
}

function isDisabled(html) {
  // The Execute button is the only button that can carry `disabled=""` in the
  // non-in-flight, valid case; treat any `disabled=""` occurrence as disabled.
  return html.includes('disabled=""');
}

describe("Execute button market-gate consistency", () => {
  it("source: disables Execute when market is not open", () => {
    expect(pageSource).toMatch(/disabled=\{!canExecute \|\| !marketOpen\}/);
  });

  it("market open + otherwise valid execution: button enabled", () => {
    const html = renderPanel({ marketStatus: { status: "open" } });
    expect(isDisabled(html)).toBe(false);
  });

  it("market closed + otherwise valid execution: button disabled", () => {
    const html = renderPanel({ marketStatus: { status: "closed" } });
    expect(isDisabled(html)).toBe(true);
  });

  it("invalid execution: button disabled", () => {
    const html = renderPanel({ marketStatus: { status: "open" }, structural: invalidStructural });
    expect(isDisabled(html)).toBe(true);
  });

  it("order already in flight: button disabled", () => {
    const html = renderPanel({ marketStatus: { status: "open" }, orderInFlight: true });
    expect(isDisabled(html)).toBe(true);
  });

  it("market state changes from open to closed: button immediately reflects the new state", () => {
    const openHtml = renderPanel({ marketStatus: { status: "open" } });
    const closedHtml = renderPanel({ marketStatus: { status: "closed" } });
    expect(isDisabled(openHtml)).toBe(false);
    expect(isDisabled(closedHtml)).toBe(true);
  });
});
