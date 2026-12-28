import { describe, it, expect } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import DashboardAnalyticsPanel from "./DashboardAnalyticsPanel";

const data = {
  symbol: "NIFTY",
  expiry_date: "2026-12-31",
  underlying_spot_price: 104,
  chain: [
    {
      strike: 100,
      call: { oi: 1000, chg_oi: 100, volume: 500, iv: 14, delta: 0.5, theta: -1, vega: 2, gamma: 0.01 },
      put: { oi: 500, chg_oi: -50, volume: 300, iv: 16, delta: -0.5, theta: -1, vega: 2, gamma: 0.02 },
    },
  ],
};

const matrix = {
  status: "ok",
  reason: null,
  message: null,
  symbol: "NIFTY",
  expiry_date: "2026-12-29",
  interval: "3min",
  as_of: "2026-12-24T11:33:00+05:30",
  universe: {
    atm_strike: 100,
    ce_strikes: [100, 105, 110, 115, 120],
    pe_strikes: [100, 95, 90, 85, 80],
    reference_spot: 101,
  },
  columns: [
    { key: "vix_down_ce_down", label: "VIX down / CE down" },
    { key: "vix_up_ce_up", label: "VIX up / CE up" },
    { key: "vix_down_pe_up", label: "VIX down / PE up" },
    { key: "vix_up_pe_down", label: "VIX up / PE down" },
    { key: "pe_down_minus_ce_down", label: "PE down \u2212 CE down" },
    { key: "ce_up_minus_pe_up", label: "CE up \u2212 PE up" },
  ],
  rows: [
    {
      key: "previous",
      label: "Previous 3-min bar",
      as_of: "2026-12-24T11:30:00+05:30",
      values: {
        vix_down_ce_down: 7,
        vix_up_ce_up: 2,
        vix_down_pe_up: 4,
        vix_up_pe_down: 1,
        pe_down_minus_ce_down: -3,
        ce_up_minus_pe_up: -2,
      },
    },
    {
      key: "reference",
      label: "Latest 3-min bar",
      as_of: "2026-12-24T11:33:00+05:30",
      values: {
        vix_down_ce_down: 9,
        vix_up_ce_up: 1,
        vix_down_pe_up: 5,
        vix_up_pe_down: 0,
        pe_down_minus_ce_down: -4,
        ce_up_minus_pe_up: -4,
      },
    },
  ],
};

function render(node) {
  return renderToStaticMarkup(node);
}

describe("DashboardAnalyticsPanel", () => {
  it("renders summary, table, and ranked blocks from the supplied chain data", () => {
    const html = render(
      <DashboardAnalyticsPanel data={data} lastUpdated={new Date("2026-12-27T09:45:00Z")} symbol="NIFTY" />
    );
    expect(html).toContain("Dashboard summary");
    expect(html).toContain("Dashboard analytics");
    expect(html).toContain("Open Interest");
    expect(html).toContain("OI &amp; Change in OI");
    expect(html).toContain("Call OI");
  });

  it("renders the scenario matrix at the top above the summary strip from the supplied payload", () => {
    const html = render(
      <DashboardAnalyticsPanel
        data={data}
        symbol="NIFTY"
        matrix={matrix}
        onRefreshMatrix={() => {}}
      />
    );
    expect(html).toContain("Top scenario matrix");
    expect(html).toContain("Previous 3-min bar");
    expect(html).toContain("Latest 3-min bar");
    expect(html).toContain("VIX down / CE down");
    expect(html).toContain("VIX up / CE up");
    expect(html).toContain("VIX down / PE up");
    expect(html).toContain("VIX up / PE down");
    expect(html).toContain("PE down \u2212 CE down");
    expect(html).toContain("CE up \u2212 PE up");
    expect(html).toContain("24 Dec 2026, 11:33 IST");
    expect(html).toContain("aria-label=\"Refresh scenario matrix\"");
    expect(html.indexOf("Top scenario matrix")).toBeLessThan(html.indexOf("Dashboard summary"));
    expect(html.indexOf("Top scenario matrix")).toBeLessThan(html.indexOf("Per-strike chain analytics"));
  });

  it("shows the matrix as unavailable rather than inventing values when no matrix payload is supplied", () => {
    const html = render(<DashboardAnalyticsPanel data={data} symbol="NIFTY" />);
    expect(html).toContain("Top scenario matrix");
    expect(html).toContain("Scenario matrix unavailable.");
    expect(html).not.toContain("VIX down / CE down");
    // Increment A content remains intact.
    expect(html).toContain("Dashboard summary");
    expect(html).toContain("Per-strike chain analytics");
  });

  it("shows an explicit loading state before the first matrix payload arrives", () => {
    const html = render(
      <DashboardAnalyticsPanel data={data} symbol="NIFTY" matrixLoading matrix={null} />
    );
    expect(html).toContain("Loading scenario matrix…");
    expect(html).not.toContain("Scenario matrix unavailable.");
  });

  it("shows a safe matrix error state while preserving the rest of the analytics view", () => {
    const html = render(
      <DashboardAnalyticsPanel
        data={data}
        symbol="NIFTY"
        matrixError="Could not reach the server."
        onRefreshMatrix={() => {}}
      />
    );
    expect(html).toContain("Scenario matrix unavailable: Could not reach the server.");
    expect(html).toContain("Dashboard summary");
    expect(html).not.toContain("NaN");
    expect(html).not.toContain("undefined");
  });

  it("scopes matrix session-expired and missing-broker states to the matrix panel", () => {
    const expired = render(
      <DashboardAnalyticsPanel
        data={data}
        symbol="NIFTY"
        matrixSessionExpired
        onRefreshMatrix={() => {}}
      />
    );
    expect(expired).toContain("Broker session expired. Log in again to refresh the scenario matrix.");
    expect(expired).toContain("Dashboard summary");
    expect(expired).toContain("Per-strike chain analytics");
    expect(expired).toContain("Refresh scenario matrix");

    const noBroker = render(
      <DashboardAnalyticsPanel
        data={data}
        symbol="NIFTY"
        matrixNoBrokerToken
        onRefreshMatrix={() => {}}
      />
    );
    expect(noBroker).toContain(
      "No broker token is available. Connect Upstox in Settings to load the scenario matrix."
    );
    expect(noBroker).toContain("Dashboard summary");
    expect(noBroker).toContain("Per-strike chain analytics");
    expect(noBroker).not.toContain("No Broker Connected");
  });

  it("renders an empty state message when no chain data is supplied", () => {
    const html = render(<DashboardAnalyticsPanel data={null} lastUpdated={null} symbol="NIFTY" />);
    expect(html).toContain("No chain data available");
    expect(html).not.toContain("NaN");
    expect(html).not.toContain("undefined");
  });

  it("passes the initial table view through for static rendering", () => {
    const html = render(<DashboardAnalyticsPanel data={data} symbol="NIFTY" initialView="gex" />);
    expect(html).toContain("Net GEX");
    expect(html).toMatch(/role="tab"[^>]*aria-selected="true"[^>]*>GEX/);
  });
});
