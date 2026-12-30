// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";
import { createMounter, stubMatchMedia } from "@/test/appTestUtils";

const h = vi.hoisted(() => {
  const state = {
    loggedIn: true,
    me: { email: "trader@example.com", display_name: "Trader" },
    expiriesReject: null,
    capital: null,
    capitalReject: null,
    orders: { orders: [] },
    ordersReject: null,
    analyticsToken: { has_analytics_token: false },
    brokerProfile: { profile: null },
    regime: { regimes: [] },
    regimeReject: null,
    gexAnalytics: null,
    latestSnapshot: null,
    marketStatus: "unknown",
    chain: null,
    lastUpdated: null,
    chainError: null,
    chainSessionExpired: false,
    feedMode: "polling",
    routerReplace: null,
    searchParams: new URLSearchParams(),
  };
  return { state };
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: (...a) => h.state.routerReplace?.(...a), push: vi.fn() }),
  useSearchParams: () => h.state.searchParams,
  usePathname: () => "/dashboard",
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(() => Promise.resolve({ logged_in: h.state.loggedIn })),
  getMe: vi.fn(() => Promise.resolve(h.state.me)),
  getExpiries: vi.fn(() => h.state.expiriesReject ? Promise.reject(h.state.expiriesReject) : Promise.resolve({ expiries: ["2026-12-31"] })),
  getPaperCapital: vi.fn(() =>
    h.state.capitalReject ? Promise.reject(h.state.capitalReject) : Promise.resolve(h.state.capital)
  ),
  getPaperOrdersFiltered: vi.fn(() =>
    h.state.ordersReject ? Promise.reject(h.state.ordersReject) : Promise.resolve(h.state.orders)
  ),
  getAnalyticsTokenStatus: vi.fn(() => Promise.resolve(h.state.analyticsToken)),
  getBrokerProfile: vi.fn(() => Promise.resolve(h.state.brokerProfile)),
  getGexRegime: vi.fn(() =>
    h.state.regimeReject ? Promise.reject(h.state.regimeReject) : Promise.resolve(h.state.regime)
  ),
  isAuthError: (e) => e?.response?.status === 401,
}));

vi.mock("@/lib/session", () => ({ captureSessionFromUrl: vi.fn() }));

vi.mock("@/components/MarketStatusProvider", () => ({
  useMarketStatus: () => ({ status: h.state.marketStatus, marketStatus: { message: "Provider message" } }),
}));

vi.mock("@/lib/useChainFeed", () => ({
  useChainFeed: () => ({
    chain: h.state.chain,
    lastUpdated: h.state.lastUpdated,
    error: h.state.chainError,
    mode: h.state.feedMode,
    sessionExpired: h.state.chainSessionExpired,
  }),
}));

vi.mock("@/lib/useGexCapture", () => ({
  useGexCapture: () => ({ analytics: h.state.gexAnalytics, captureCount: 0, latestSnapshot: h.state.latestSnapshot }),
}));

import HomeCommandCentre from "./page";

function makeChain() {
  return {
    symbol: "NIFTY",
    expiry_date: "2026-12-31",
    underlying_spot_price: 25123.45,
    chain: [],
  };
}

function reset(overrides = {}) {
  Object.assign(
    h.state,
    {
      loggedIn: true,
      me: { email: "trader@example.com", display_name: "Trader" },
      expiriesReject: null,
      capital: {
        paper_available_cash: { value: 100000, source: "CALCULATED", status: "available" },
        capital_used: { value: 12500, source: "CALCULATED", status: "available" },
        paper_starting_capital: { value: 500000, source: "CALCULATED", status: "available" },
        status: "available",
      },
      capitalReject: null,
      orders: { orders: [] },
      ordersReject: null,
      analyticsToken: { connected: false },
      brokerProfile: { profile: null },
      regime: { regimes: [] },
      regimeReject: null,
      gexAnalytics: null,
      latestSnapshot: null,
      marketStatus: "open",
      chain: null,
      lastUpdated: null,
      chainError: null,
      chainSessionExpired: false,
      feedMode: "polling",
      routerReplace: vi.fn(),
      searchParams: new URLSearchParams(),
    },
    overrides
  );
}

const { mount, flush, unmountAll } = createMounter(HomeCommandCentre);

function tileContents(container, label) {
  return [...container.querySelectorAll("div")]
    .filter((el) => el.children.length === 0 && el.textContent.trim() === label)
    .map((el) => el.parentElement?.textContent ?? "");
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia();
  reset();
});
afterEach(() => unmountAll());

describe("Home Command Centre (/dashboard)", () => {
  it("is a Command Centre, not the option-chain screen", async () => {
    const { container } = mount();
    await flush();
    expect(container.querySelector("h1").textContent).toContain("Trader");
    expect(container.textContent).toContain("Command Centre");
    // The option chain table itself is not rendered on Home.
    expect(container.querySelector("table thead th")).toBeNull();
  });

  it("shows the authoritative market session and never infers it from the clock", async () => {
    reset({ marketStatus: "closed" });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("MARKET CLOSED");
    reset({ marketStatus: "unknown" });
    const second = mount();
    await flush();
    expect(second.container.textContent).toContain("MARKET UNKNOWN");
  });

  it("renders real paper-capital values and honest unavailable metrics", async () => {
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("₹1,00,000.00");
    expect(container.textContent).toContain("₹5,00,000.00");
  });

  it("labels live chain GEX separately from a timestamped historical regime", async () => {
    reset({
      gexAnalytics: { current: { netGex: 123456 } },
      regime: {
        regimes: [{
          timestamp: "2026-12-29T03:45:00Z",
          regime: "NEGATIVE_GAMMA",
          netGex: -987654,
          regimeTransition: null,
        }],
      },
    });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Live chain Net GEX");
    expect(container.textContent).toContain("Historical gamma regime");
    expect(container.textContent).toContain("Last stored observation:");
    expect(container.textContent).toContain("29/12/2026");
  });

  it("labels paper cash as available cash rather than equity", async () => {
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Available cash");
    expect(container.textContent).not.toContain("Equity");
  });

  it("keeps distinct connection states (identity, market data, broker)", async () => {
    reset({ analyticsToken: { connected: false }, brokerProfile: { profile: null } });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("StrikeNova identity");
    expect(container.textContent).toContain("Market data access");
    expect(container.textContent).toContain("Broker connection");
    expect(container.textContent).toContain("Not connected");
  });

  it("turns an expiry-request 401 into an expired-session state", async () => {
    reset({ expiriesReject: { response: { status: 401 }, message: "session expired" } });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Your session has expired");
    expect(container.textContent).not.toContain("Welcome back");
  });

  it("honors the market-data feed's session-expired signal after identity verification", async () => {
    reset({ chainSessionExpired: true });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Your session has expired");
    expect(container.textContent).not.toContain("Welcome back");
  });

  it("shows a stale banner instead of claiming live data when the chain feed errors", async () => {
    reset({ chainError: "feed down", lastUpdated: new Date() });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Market-data refresh failed");
    expect(container.textContent).toContain("STALE");
  });

  it("forwards the legacy ?view=chain deep link to the Market Explorer chain", async () => {
    reset({ searchParams: new URLSearchParams("view=chain") });
    mount();
    await flush();
    expect(h.state.routerReplace).toHaveBeenCalledWith("/market?tab=chain");
  });

  it("shows a session-expired state without clobbering identity", async () => {
    reset({ loggedIn: false });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Your session has expired");
  });

  it("surfaces capital errors with a retry instead of zero-filling", async () => {
    reset({ capitalReject: { message: "capital unavailable" } });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("capital unavailable");
    expect(container.textContent).toContain("Retry");
  });

  it("shows a fresh live snapshot's Net GEX and freshness label instead of a persisted history value", async () => {
    reset({
      latestSnapshot: { capturedAt: new Date().toISOString(), netGex: 123456 },
      gexAnalytics: { current: { netGex: 987654 } },
    });
    const { container } = mount();
    await flush();
    const [tile] = tileContents(container, "Live chain Net GEX");
    expect(tile).toContain("+₹1.23 L");
    expect(tile).not.toContain("+₹9.88 L");
    expect(tile).toContain("Calculated from the current option-chain payload");
  });

  it("keeps a fresh live value when historical analytics arrive after the capture", async () => {
    reset({
      latestSnapshot: { capturedAt: new Date().toISOString(), netGex: 123456 },
      gexAnalytics: null,
    });
    const { container, root } = mount();
    await flush();
    expect(tileContents(container, "Live chain Net GEX")[0]).toContain("+₹1.23 L");

    h.state.gexAnalytics = { current: { netGex: 987654 } };
    await act(async () => {
      root.render(<HomeCommandCentre />);
      await Promise.resolve();
    });
    await flush();

    const [tile] = tileContents(container, "Live chain Net GEX");
    expect(tile).toContain("+₹1.23 L");
    expect(tile).not.toContain("+₹9.88 L");
    expect(tile).toContain("Calculated from the current option-chain payload");
  });

  it("shows no live Net GEX and a stale label for an expired capture", async () => {
    reset({
      latestSnapshot: {
        capturedAt: new Date(Date.now() - 11 * 60 * 1000).toISOString(),
        netGex: 123456,
      },
    });
    const { container } = mount();
    await flush();
    const [tile] = tileContents(container, "Live chain Net GEX");
    expect(tile).toContain("—");
    expect(tile).not.toContain("+₹1.23 L");
    expect(tile).toContain("Live GEX capture is stale");
  });

  it("fails safely for missing, invalid and future-dated capture timestamps", async () => {
    const values = [undefined, "not-a-timestamp", new Date(Date.now() + 5 * 60 * 1000).toISOString()];
    for (const capturedAt of values) {
      reset({ latestSnapshot: { capturedAt, netGex: 123456 } });
      const { container } = mount();
      await flush();
      const [tile] = tileContents(container, "Live chain Net GEX");
      expect(tile).toContain("—");
      expect(tile).not.toContain("+₹1.23 L");
      expect(tile).toContain("Live GEX capture is stale");
      unmountAll();
    }
  });

  it("does not present a retained previous snapshot as current when the live feed fails", async () => {
    reset({
      latestSnapshot: { capturedAt: new Date().toISOString(), netGex: 123456 },
      chainError: "feed down",
      lastUpdated: new Date(),
    });
    const { container } = mount();
    await flush();
    const [tile] = tileContents(container, "Live chain Net GEX");
    expect(tile).toContain("—");
    expect(tile).not.toContain("+₹1.23 L");
    expect(tile).toContain("Live GEX capture is stale");
    expect(container.textContent).toContain("Market-data refresh failed");
  });
});
