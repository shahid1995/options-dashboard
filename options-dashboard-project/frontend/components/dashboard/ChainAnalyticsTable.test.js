// @vitest-environment jsdom
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";
import { renderToStaticMarkup } from "react-dom/server";
import ChainAnalyticsTable from "./ChainAnalyticsTable";
import { buildDashboardModel } from "@/lib/dashboard/chainModel";

const payload = {
  symbol: "NIFTY",
  expiry_date: "2026-12-31",
  underlying_spot_price: 104,
  chain: [
    {
      strike: 100,
      call: { oi: 1000, chg_oi: 100, volume: 500, iv: 14, delta: 0.5, theta: -1, vega: 2, gamma: 0.01 },
      put: { oi: 500, chg_oi: -50, volume: 300, iv: 16, delta: -0.5, theta: -1, vega: 2, gamma: 0.02 },
    },
    {
      strike: 110,
      call: { oi: 200, chg_oi: null, volume: null, iv: null, delta: 0.3, theta: -1, vega: 1, gamma: 0.02 },
      put: { oi: null, chg_oi: 20, volume: 100, iv: 18, delta: -0.3, theta: -1, vega: 1, gamma: null },
    },
    {
      strike: 120,
      call: { oi: 300, chg_oi: -10, volume: 200, iv: 15, delta: 0.2, theta: -0.5, vega: 1, gamma: 0.005 },
      put: { oi: 800, chg_oi: 30, volume: 400, iv: 17, delta: -0.2, theta: -0.5, vega: 1, gamma: 0.01 },
    },
  ],
};

const model = buildDashboardModel(payload);

function render(node) {
  return renderToStaticMarkup(node);
}

describe("ChainAnalyticsTable", () => {
  it("renders accessible view tabs and defaults to OI view", () => {
    const html = render(<ChainAnalyticsTable model={model} />);
    expect(html).toContain('role="tablist"');
    expect(html).toContain("OI &amp; Change in OI");
    expect(html).toContain("Volume");
    expect(html).toContain("Greeks");
    expect(html).toContain("GEX");
    expect(html).toMatch(/role="tab"[^>]*aria-selected="true"[^>]*>OI &amp; Change in OI/);
  });

  it("shows Call/Put OI and change in OI with missing values as em dashes", () => {
    const html = render(<ChainAnalyticsTable model={model} initialView="oi" />);
    expect(html).toContain("Call OI");
    expect(html).toContain("Call Chg OI");
    expect(html).toContain("Put OI");
    expect(html).toContain("Put Chg OI");
    expect(html).toContain("1,000");
    expect(html).toContain("+100");
    expect(html).toContain("-50");
    expect(html).toContain("—");
    // Row 2: call chg_oi and put OI are missing.
    expect(html).not.toContain("NaN");
    expect(html).not.toContain("undefined");
  });

  it("shows Call/Put volume in fetched row order", () => {
    const html = render(<ChainAnalyticsTable model={model} initialView="volume" />);
    expect(html).toContain("Call Volume");
    expect(html).toContain("Put Volume");
    expect(html).toContain("500");
    expect(html).toContain("300");
    expect(html).toContain("400");
    const i100 = html.indexOf(">100<");
    const i110 = html.indexOf(">110<");
    const i120 = html.indexOf(">120<");
    expect(i100).toBeGreaterThan(-1);
    expect(i110).toBeGreaterThan(i100);
    expect(i120).toBeGreaterThan(i110);
  });

  it("shows a single Greek representation for both sides", () => {
    const html = render(<ChainAnalyticsTable model={model} initialView="greeks" />);
    for (const label of [
      "Call IV",
      "Call Delta",
      "Call Gamma",
      "Call Theta",
      "Call Vega",
      "Put IV",
      "Put Delta",
      "Put Gamma",
      "Put Theta",
      "Put Vega",
    ]) {
      expect(html).toContain(label);
    }
    expect(html).toContain("0.01");
    expect(html).toContain("0.02");
    expect(html).toContain("-0.5");
    expect(html).toContain("—");
  });

  it("shows canonical per-strike GEX and preserves partial markers", () => {
    const html = render(<ChainAnalyticsTable model={model} initialView="gex" />);
    expect(html).toContain("Call GEX");
    expect(html).toContain("Put GEX");
    expect(html).toContain("Net GEX");
    expect(html).toContain("+₹1,082");
    expect(html).toContain("−₹1,082");
    expect(html).toContain("partial");
    expect(html).toContain("available");
    expect(html).toContain("—");
  });

  it("renders whatever strikes the feed provides without hardcoding a range", () => {
    const rows = Array.from({ length: 27 }, (_, i) => ({
      strike: 24000 + i * 50,
      call: { oi: i + 1 },
      put: { oi: 100 - i },
    }));
    const m = buildDashboardModel({ symbol: "NIFTY", expiry_date: "2026-12-31", underlying_spot_price: 24625, chain: rows });
    const html = render(<ChainAnalyticsTable model={m} initialView="oi" />);
    for (const row of rows) {
      expect(html).toContain(`>${row.strike.toLocaleString("en-IN")}<`);
    }
    expect(html).not.toContain("25,850");
  });
});

const mounted = [];

function mountTable(props = {}) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(<ChainAnalyticsTable model={model} {...props} />);
  });
  mounted.push({ root, container });
  return {
    container,
    tabs: () => Array.from(container.querySelectorAll('[role="tab"]')),
    panel: () => container.querySelector("#chain-analytics-panel"),
  };
}

function pressKey(target, key) {
  act(() => {
    target.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
  });
}

function expectTabState(app, activeIndex) {
  const tabs = app.tabs();
  tabs.forEach((tab, index) => {
    expect(tab.getAttribute("aria-selected")).toBe(index === activeIndex ? "true" : "false");
    expect(tab.getAttribute("tabindex")).toBe(index === activeIndex ? "0" : "-1");
  });
  expect(app.panel().getAttribute("aria-labelledby")).toBe(tabs[activeIndex].id);
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
});

afterEach(() => {
  while (mounted.length) {
    const { root, container } = mounted.pop();
    act(() => root.unmount());
    container.remove();
  }
});

describe("ChainAnalyticsTable keyboard navigation", () => {
  it("uses roving tabindex and wraps ArrowRight/ArrowLeft with Home/End", () => {
    const app = mountTable();
    const tabs = app.tabs();
    expect(tabs.map((tab) => tab.id)).toEqual([
      "chain-view-tab-oi",
      "chain-view-tab-volume",
      "chain-view-tab-greeks",
      "chain-view-tab-gex",
    ]);
    for (const tab of tabs) {
      expect(tab.getAttribute("aria-controls")).toBe("chain-analytics-panel");
      expect(tab.tabIndex).toBe(tab === tabs[0] ? 0 : -1);
    }
    expectTabState(app, 0);

    act(() => tabs[0].focus());
    pressKey(tabs[0], "ArrowRight");
    expectTabState(app, 1);
    expect(document.activeElement).toBe(tabs[1]);

    pressKey(tabs[1], "ArrowRight");
    expectTabState(app, 2);
    expect(document.activeElement).toBe(tabs[2]);

    pressKey(tabs[2], "ArrowLeft");
    expectTabState(app, 1);
    expect(document.activeElement).toBe(tabs[1]);

    // ArrowLeft wraps from the first tab to the last; ArrowRight wraps back.
    pressKey(tabs[0], "ArrowLeft");
    expectTabState(app, 3);
    expect(document.activeElement).toBe(tabs[3]);
    expect(app.container.textContent).toContain("Call GEX");

    pressKey(tabs[3], "ArrowRight");
    expectTabState(app, 0);
    expect(document.activeElement).toBe(tabs[0]);
    expect(app.container.textContent).toContain("Call OI");

    pressKey(tabs[0], "End");
    expectTabState(app, 3);
    expect(document.activeElement).toBe(tabs[3]);
    expect(app.container.textContent).toContain("Call GEX");

    pressKey(tabs[3], "Home");
    expectTabState(app, 0);
    expect(document.activeElement).toBe(tabs[0]);
    expect(app.container.textContent).toContain("Call OI");
  });

  it("respects initialView, ignores unrelated keys, and preserves button activation", () => {
    const app = mountTable({ initialView: "greeks" });
    const tabs = app.tabs();
    expectTabState(app, 2);
    expect(document.activeElement).not.toBe(tabs[2]);

    act(() => tabs[2].focus());
    pressKey(tabs[2], "ArrowDown");
    expectTabState(app, 2);
    expect(document.activeElement).toBe(tabs[2]);

    // Enter/Space are left to native button activation: keydown is not
    // cancelled, and the resulting click selects the tab.
    act(() => tabs[1].focus());
    const enterEvent = new KeyboardEvent("keydown", {
      key: "Enter",
      bubbles: true,
      cancelable: true,
    });
    act(() => tabs[1].dispatchEvent(enterEvent));
    expect(enterEvent.defaultPrevented).toBe(false);
    act(() => tabs[1].click());
    expectTabState(app, 1);
    expect(app.container.textContent).toContain("Call Volume");

    const spaceEvent = new KeyboardEvent("keydown", {
      key: " ",
      bubbles: true,
      cancelable: true,
    });
    act(() => tabs[3].dispatchEvent(spaceEvent));
    expect(spaceEvent.defaultPrevented).toBe(false);
    act(() => tabs[3].click());
    expectTabState(app, 3);
    expect(app.container.textContent).toContain("Call GEX");
  });
});
