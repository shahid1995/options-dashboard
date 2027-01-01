// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";
import { createMounter, click, stubMatchMedia } from "@/test/appTestUtils";

const h = vi.hoisted(() => {
  const state = {
    loggedIn: true,
    me: { email: "trader@example.com", display_name: "Trader" },
    expiriesReject: null,
    expiries: ["2026-12-31"],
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
    gexOptions: null,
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
  getExpiries: vi.fn(() => h.state.expiriesReject ? Promise.reject(h.state.expiriesReject) : Promise.resolve({ expiries: h.state.expiries ?? ["2026-12-31"] })),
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
  useGexCapture: (_chain, options) => {
    h.state.gexOptions = options;
    return { analytics: h.state.gexAnalytics, captureCount: 0, latestSnapshot: h.state.latestSnapshot };
  },
}));

import HomeCommandCentre from "./page";
import { getBrokerProfile, getExpiries, getPaperCapital, getPaperOrdersFiltered } from "@/lib/api";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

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
      expiries: ["2026-12-31"],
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
      gexOptions: null,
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

function findButton(container, text) {
  return [...container.querySelectorAll("button")].find((b) => b.textContent.trim().includes(text));
}

function retryForMessage(container, message) {
  const alert = [...container.querySelectorAll('[role="alert"]')].find((el) =>
    el.textContent.includes(message)
  );
  return alert?.querySelector("button") ?? null;
}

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
  getExpiries.mockReset();
  getExpiries.mockImplementation(() =>
    h.state.expiriesReject
      ? Promise.reject(h.state.expiriesReject)
      : Promise.resolve({ expiries: h.state.expiries ?? ["2026-12-31"] })
  );
  getPaperCapital.mockReset();
  getPaperCapital.mockImplementation(() =>
    h.state.capitalReject ? Promise.reject(h.state.capitalReject) : Promise.resolve(h.state.capital)
  );
  getPaperOrdersFiltered.mockReset();
  getPaperOrdersFiltered.mockImplementation(() =>
    h.state.ordersReject ? Promise.reject(h.state.ordersReject) : Promise.resolve(h.state.orders)
  );
  getBrokerProfile.mockReset();
  getBrokerProfile.mockImplementation(() => Promise.resolve(h.state.brokerProfile));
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
    expect(container.textContent).toContain("9:15:00 am");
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

  it("shows a generic forbidden market-data state without claiming an entitlement restriction", async () => {
    reset({
      analyticsToken: {
        has_analytics_token: true,
        valid: false,
        status: "forbidden",
        message: "Upstox refused market-data access for this token (HTTP 403 forbidden). Check the token and app permissions.",
      },
    });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Access denied");
    expect(container.textContent).toContain("HTTP 403 forbidden");
    expect(container.textContent).not.toContain("No market data access");
    expect(container.textContent).not.toContain("Upstox Plus");
  });

  it("does not load persisted GEX history on the dashboard hook", async () => {
    mount();
    await flush();
    expect(h.state.gexOptions).toMatchObject({ loadHistory: false, symbol: "NIFTY" });
  });

  it("shows a network expiry error with Retry and recovers on the same symbol", async () => {
    getExpiries.mockRejectedValueOnce(new Error("network down"));
    const { container } = mount();
    await flush();

    const alert = [...container.querySelectorAll('[role="alert"]')].find((el) =>
      el.textContent.includes("network down")
    );
    expect(alert).toBeTruthy();
    expect(container.textContent).toContain("Welcome back");
    expect(container.textContent).not.toContain("Your session has expired");
    expect(container.textContent).not.toContain("Connect market data to load quotes");
    expect(getExpiries).toHaveBeenNthCalledWith(1, "NIFTY");

    const retry = alert.querySelector("button");
    expect(retry).toBeTruthy();
    click(retry);
    await flush();

    expect(getExpiries).toHaveBeenCalledTimes(2);
    expect(getExpiries).toHaveBeenNthCalledWith(2, "NIFTY");
    expect(container.textContent).not.toContain("network down");
    expect(h.state.gexOptions.expiry).toBe("2026-12-31");
  });

  it("shows an HTTP 5xx expiry error without signing the user out", async () => {
    getExpiries.mockRejectedValueOnce({
      response: { status: 503 },
      message: "Service Unavailable",
    });
    const { container } = mount();
    await flush();

    expect(container.textContent).toContain("Service Unavailable");
    expect(container.textContent).toContain("Welcome back");
    expect(container.textContent).not.toContain("Your session has expired");
    expect(retryForMessage(container, "Service Unavailable")).toBeTruthy();
  });

  it("turns an expiry-request 401 into an expired-session state", async () => {
    reset({ expiriesReject: { response: { status: 401 }, message: "session expired" } });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Your session has expired");
    expect(container.textContent).not.toContain("Welcome back");
  });

  it("explains an empty expiry list instead of asking to connect market data", async () => {
    getExpiries.mockResolvedValueOnce({ expiries: [] });
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("No expiries available for NIFTY");
    expect(container.textContent).not.toContain("Connect market data to load quotes");
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(findButton(container, "Retry")).toBeUndefined();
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

  it("clears a stale broker profile when a later refresh fails and restores it on success", async () => {
    const capital = {
      paper_available_cash: { value: 100000, source: "CALCULATED", status: "available" },
      capital_used: { value: 12500, source: "CALCULATED", status: "available" },
      paper_starting_capital: { value: 500000, source: "CALCULATED", status: "available" },
      status: "available",
    };
    getBrokerProfile
      .mockResolvedValueOnce({ profile: { name: "Trader One" } })
      .mockRejectedValueOnce(new Error("broker refresh failed"))
      .mockResolvedValueOnce({ profile: { name: "Trader Two" } });
    getPaperCapital
      .mockRejectedValueOnce(new Error("capital unavailable"))
      .mockResolvedValueOnce(capital)
      .mockResolvedValueOnce(capital);
    getPaperOrdersFiltered
      .mockResolvedValueOnce({ orders: [] })
      .mockRejectedValueOnce(new Error("orders unavailable"))
      .mockResolvedValueOnce({ orders: [] });

    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Broker OAuth session is active");

    click(retryForMessage(container, "capital unavailable"));
    await flush();
    expect(container.textContent).toContain("broker refresh failed");
    expect(container.textContent).toContain("Error");
    expect(container.textContent).not.toContain("Broker OAuth session is active");
    expect(getBrokerProfile).toHaveBeenCalledTimes(2);

    click(retryForMessage(container, "orders unavailable"));
    await flush();
    expect(container.textContent).not.toContain("broker refresh failed");
    expect(container.textContent).toContain("Broker OAuth session is active");
    expect(container.textContent).toContain("Connected");
    expect(getBrokerProfile).toHaveBeenCalledTimes(3);
  });

  it("does not let an older loadAll broker response overwrite a newer refresh", async () => {
    const capital = {
      paper_available_cash: { value: 100000, source: "CALCULATED", status: "available" },
      capital_used: { value: 12500, source: "CALCULATED", status: "available" },
      paper_starting_capital: { value: 500000, source: "CALCULATED", status: "available" },
      status: "available",
    };
    const older = deferred();
    const newer = deferred();
    getBrokerProfile.mockResolvedValueOnce({ profile: { name: "Initial" } });
    getPaperCapital
      .mockRejectedValueOnce(new Error("capital unavailable"))
      .mockResolvedValue(capital);
    getPaperOrdersFiltered.mockRejectedValueOnce(new Error("orders unavailable"));
    getBrokerProfile
      .mockImplementationOnce(() => older.promise)
      .mockImplementationOnce(() => newer.promise);

    const { container } = mount();
    await flush();
    const retries = [...container.querySelectorAll('[role="alert"] button')].filter((b) =>
      b.textContent.includes("Retry")
    );
    expect(retries.length).toBeGreaterThanOrEqual(2);

    // Two retries start in one batch before React removes the error controls.
    act(() => {
      retries[0].dispatchEvent(new MouseEvent("click", { bubbles: true }));
      retries[1].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    await flush();
    expect(getBrokerProfile).toHaveBeenCalledTimes(3);

    newer.resolve({ profile: { name: "Newer" } });
    await flush();
    expect(container.textContent).toContain("Broker OAuth session is active");

    older.reject(new Error("older refresh failed"));
    await flush();
    expect(container.textContent).not.toContain("older refresh failed");
    expect(container.textContent).toContain("Broker OAuth session is active");
    expect(container.textContent).not.toContain("Error");
  });
});
