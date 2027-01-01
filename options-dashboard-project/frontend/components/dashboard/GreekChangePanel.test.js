// @vitest-environment jsdom
import { describe, expect, it, vi, beforeEach } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

const h = vi.hoisted(() => ({
  feedCalls: [],
  openingArgs: [],
  opening: null,
  feeds: {},
}));

vi.mock("@/lib/useChainFeed", () => ({
  useChainFeed: (symbol, expiry, enabled) => {
    h.feedCalls.push({ symbol, expiry, enabled });
    if (!enabled) {
      return {
        chain: null, lastUpdated: null, error: null, mode: null,
        sessionExpired: false, noBrokerToken: false,
      };
    }
    return h.feeds[expiry] || {
      chain: null, lastUpdated: null, error: null, mode: null,
      sessionExpired: false, noBrokerToken: false,
    };
  },
}));

vi.mock("@/lib/useOpeningGreeks", () => ({
  useOpeningGreeks: (symbol, enabled, liveSpot) => {
    h.openingArgs.push({ symbol, enabled, liveSpot });
    return h.opening;
  },
}));

import GreekChangePanel from "./GreekChangePanel";

const CURRENT = "2026-12-28";
const NEXT = "2026-12-31";

function openingPayload(overrides = {}) {
  return {
    status: "complete",
    reason: null,
    message: null,
    symbol: "NIFTY",
    trade_date: CURRENT,
    pair: { current_expiry: CURRENT, next_expiry: NEXT },
    opening: {
      as_of: "2026-12-28T09:15:00+05:30",
      spot: 25000,
      atm: 25000,
      price_source: "first_3m_candle_open",
      greeks_source: "striknova_bs_model",
      units: { delta: "per_underlying_point", theta: "per_calendar_day", vega: "per_volatility_point" },
      lot_multiplier: 1,
    },
    contracts: [CURRENT, NEXT].flatMap((expiry) =>
      ["CE", "PE"].map((side) => ({
        expiry,
        strike: 25000,
        side,
        status: "available",
        reason: null,
        delta: side === "CE" ? 0.5 : -0.5,
        theta: -1,
        vega: 2,
      }))
    ),
    failures: [],
    omitted_contract_count: 0,
    ...overrides,
  };
}

function chain(expiry, spot = 25000, chainRows = null) {
  return {
    expiry_date: expiry,
    underlying_spot_price: spot,
    chain: chainRows || [
      {
        strike: 25000,
        call: { delta: 0.6, theta: -2, vega: 10 },
        put: { delta: -1, theta: -2.5, vega: 8 },
      },
    ],
  };
}

function openingState(overrides = {}) {
  return {
    payload: openingPayload(),
    loading: false,
    error: null,
    sessionExpired: false,
    noBrokerToken: false,
    reload: vi.fn(),
    today: CURRENT,
    extension: {
      required: false,
      covered: true,
      loading: false,
      error: null,
      errorCode: null,
      retrying: false,
      atm: null,
    },
    ...overrides,
  };
}

function renderPanel(props) {
  return renderToStaticMarkup(
    React.createElement(GreekChangePanel, {
      symbol: "NIFTY",
      selectedExpiry: CURRENT,
      selectedChain: chain(CURRENT),
      selectedLastUpdated: new Date("2026-12-28T04:00:00Z"),
      selectedError: null,
      selectedMode: "live",
      ...props,
    })
  );
}

beforeEach(() => {
  h.feedCalls = [];
  h.openingArgs = [];
  h.opening = openingState();
  h.feeds = {
    [CURRENT]: {
      chain: chain(CURRENT),
      lastUpdated: new Date("2026-12-28T04:00:00Z"),
      error: null,
      mode: "live",
    },
    [NEXT]: {
      chain: chain(NEXT),
      lastUpdated: new Date("2026-12-28T04:00:00Z"),
      error: null,
      mode: "live",
    },
  };
});

describe("GreekChangePanel feed ceiling", () => {
  it("reuses the selected expiry feed instead of opening a duplicate subscription", () => {
    renderPanel({ selectedExpiry: CURRENT, selectedChain: null });
    const current = h.feedCalls.find((c) => c.expiry === CURRENT);
    const next = h.feedCalls.find((c) => c.expiry === NEXT);
    expect(current).toEqual({ symbol: "NIFTY", expiry: CURRENT, enabled: false });
    expect(next).toEqual({ symbol: "NIFTY", expiry: NEXT, enabled: true });
    expect(h.feedCalls.filter((c) => c.enabled)).toHaveLength(1);
  });

  it("reuses the selected next-expiry feed as well", () => {
    renderPanel({ selectedExpiry: NEXT, selectedChain: { expiry_date: NEXT, chain: [] } });
    expect(h.feedCalls.filter((c) => c.enabled)).toEqual([
      { symbol: "NIFTY", expiry: CURRENT, enabled: true },
    ]);
  });

  it("opens at most two additional feeds when the selected expiry is outside the pair", () => {
    renderPanel({ selectedExpiry: "2027-01-07", selectedChain: { expiry_date: "2027-01-07", chain: [] } });
    expect(h.feedCalls.filter((c) => c.enabled)).toEqual([
      { symbol: "NIFTY", expiry: CURRENT, enabled: true },
      { symbol: "NIFTY", expiry: NEXT, enabled: true },
    ]);
    expect(h.feedCalls.some((c) => c.expiry === "2027-01-07")).toBe(false);
  });
});

describe("GreekChangePanel live spot and model wiring", () => {
  it("passes the selected chain's authoritative live spot into the extension hook and model", () => {
    const html = renderPanel({
      selectedExpiry: CURRENT,
      selectedChain: chain(CURRENT, 25400),
    });
    expect(h.openingArgs.at(-1)).toEqual({ symbol: "NIFTY", enabled: true, liveSpot: 25400 });
    expect(html).toContain("Greek change - opening to live");
  });

  it("falls back to a pair feed spot for the model when the selected chain has no spot", () => {
    h.feeds[CURRENT] = {
      chain: chain(CURRENT, 25400),
      lastUpdated: new Date("2026-12-28T04:00:00Z"),
      error: null,
      mode: "live",
    };
    const html = renderPanel({ selectedExpiry: "2027-01-07", selectedChain: { expiry_date: "2027-01-07", chain: [] } });
    expect(h.openingArgs.at(-1).liveSpot).toBeNull();
    // Current feed's spot drives the model's live ATM.
    expect(html).toContain("Greek change - opening to live");
  });

  it("shows the model-derived provenance, opening trade date and never renders raw Greek levels", () => {
    const html = renderPanel();
    expect(html).toContain("StrikeNova model from the 09:15 IST first 3-minute candle open");
    expect(html).toContain("Opening trade date 2026-12-28");
    expect(html).toContain("Opening 2026-12-28 09:15 IST");
    expect(html).toContain("Delta");
    expect(html).toContain("Theta");
    expect(html).toContain("D Vega");
    expect(html).toContain("S Vega");
    expect(html).toContain("0.10"); // live 0.6 - opening 0.5
    expect(html).not.toContain("A22");
    expect(html).not.toContain("gamma");
  });

  it("keeps S Vega visible while marking dynamic metrics unavailable during a pending extension", () => {
    h.opening = openingState({
      payload: openingPayload({ ...openingPayload(), opening: { ...openingPayload().opening, spot: 25000, atm: 25000 } }),
      extension: { required: true, covered: false, loading: true, error: null, errorCode: null, retrying: false, atm: 25400 },
    });
    const html = renderPanel({ selectedExpiry: CURRENT, selectedChain: chain(CURRENT, 25400) });
    expect(html).toContain("Extending opening data for live ATM 25400");
    expect(html).toContain("dynamic opening extension pending");
    expect(html).toContain("--");
  });

  it("surfaces a failed extension with an explicit error and retry control", () => {
    h.opening = openingState({
      extension: { required: true, covered: false, loading: false, error: "Broker timeout", errorCode: "extension_error", retrying: false },
    });
    const html = renderPanel({ selectedExpiry: CURRENT, selectedChain: chain(CURRENT, 25400) });
    expect(html).toContain("Dynamic opening extension failed: Broker timeout");
    expect(html).toContain("Retry opening data");
  });
});

describe("GreekChangePanel availability and errors", () => {
  it("marks missing opening baseline contracts explicitly instead of silently summing", () => {
    h.opening = openingState({ payload: openingPayload({ contracts: [] }) });
    const html = renderPanel();
    expect(html).toContain("opening baseline contract missing");
    expect(html).toContain("--");
    expect(html).toContain("unavailable, not zero");
  });

  it("shows an explicit incomplete-opening notice and retry", () => {
    h.opening = openingState({
      payload: openingPayload({
        status: "incomplete",
        reason: "opening_contracts_unavailable",
        message: "One or more required 09:15 opening inputs are unavailable.",
      }),
    });
    const html = renderPanel();
    expect(html).toContain("Opening baseline incomplete");
    expect(html).toContain("Retry opening data");
  });

  it("shows stale live data rather than presenting it as current", () => {
    const stale = {
      chain: chain(CURRENT),
      lastUpdated: new Date("2026-12-27T04:00:00Z"),
      error: null,
      mode: "live",
    };
    h.feeds[CURRENT] = stale;
    h.feeds[NEXT] = { ...stale, chain: chain(NEXT) };
    const html = renderPanel({ selectedLastUpdated: stale.lastUpdated });
    expect(html).toContain("Live data is from 2026-12-27");
    expect(html).toContain("opening trade date is 2026-12-28");
  });

  it("shows a stale opening baseline as unavailable with the date context", () => {
    h.opening = openingState({
      payload: openingPayload({ trade_date: "2026-12-27" }),
    });
    const html = renderPanel();
    expect(html).toContain("Opening snapshot is from 2026-12-27");
    expect(html).toContain("wait for the 2026-12-28 09:15 IST opening");
    expect(html).toContain("Retry");
  });

  it("renders auth and broker-token errors without fetching more data", () => {
    h.opening = openingState({ payload: null, sessionExpired: true });
    expect(renderPanel()).toContain("Session expired");
    h.opening = openingState({ payload: null, noBrokerToken: true });
    expect(renderPanel()).toContain("Connect your broker");
  });

  it("supports only NIFTY", () => {
    const html = renderPanel({ symbol: "BANKNIFTY" });
    expect(html).toContain("supports NIFTY only");
    expect(h.openingArgs.at(-1)).toEqual({ symbol: "BANKNIFTY", enabled: false, liveSpot: 25000 });
  });
});
