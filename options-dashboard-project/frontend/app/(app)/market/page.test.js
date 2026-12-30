// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, stubMatchMedia, click } from "@/test/appTestUtils";

const h = vi.hoisted(() => ({
  tab: "overview",
  search: null,
  routerReplace: vi.fn(),
  expiryReject: null,
  expiryCalls: [],
  sessionError: null,
  feedSessionExpired: false,
  feedNoBrokerToken: false,
}));

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(h.search ?? ("tab=" + h.tab)),
  useRouter: () => ({ replace: (...args) => h.routerReplace(...args) }),
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(() => h.sessionError ? Promise.reject(h.sessionError) : Promise.resolve({ logged_in: true })),
  getExpiries: vi.fn((symbol) => {
    h.expiryCalls.push(symbol);
    if (h.expiryReject) return Promise.reject(h.expiryReject);
    return Promise.resolve({ expiries: ["2026-12-31"] });
  }),
  isAuthError: (error) => error?.response?.status === 401,
}));

vi.mock("@/lib/session", () => ({ captureSessionFromUrl: vi.fn() }));
vi.mock("@/components/MarketStatusProvider", () => ({
  useMarketStatus: () => ({ status: "closed", marketStatus: { status: "closed" } }),
}));
vi.mock("@/lib/useChainFeed", () => ({
  useChainFeed: () => ({
    chain: null,
    lastUpdated: null,
    error: null,
    mode: "polling",
    sessionExpired: h.feedSessionExpired,
    noBrokerToken: h.feedNoBrokerToken,
  }),
}));
vi.mock("@/components/market/OptionChainSurface", () => ({
  default: ({ panel, symbol, onSymbolChange }) => (
    <div data-testid="option-chain" data-panel={panel} data-symbol={symbol}>
      <button type="button" onClick={() => onSymbolChange?.("BANKNIFTY")}>Change instrument</button>
    </div>
  ),
}));

import MarketExplorerPage from "./page";

const { mount, flush, unmountAll } = createMounter(MarketExplorerPage);

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia();
  h.tab = "overview";
  h.search = null;
  h.routerReplace = vi.fn();
  h.expiryReject = null;
  h.expiryCalls = [];
  h.sessionError = null;
  h.feedSessionExpired = false;
  h.feedNoBrokerToken = false;
});
afterEach(() => unmountAll());

describe("Market Explorer chain and expiry state", () => {
  it("mounts OptionChainSurface for a direct chain URL without waiting for Overview expiries", async () => {
    h.tab = "chain";
    const { container } = mount();
    await flush();
    expect(container.querySelector('[data-testid="option-chain"]')).not.toBeNull();
    expect(h.expiryCalls).toEqual([]);
  });

  it("updates the URL when the user switches tabs and preserves other query values", async () => {
    h.search = "tab=overview&symbol=BANKNIFTY";
    const { container } = mount();
    await flush();
    const chainTab = [...container.querySelectorAll('[role="tab"]')].find((tab) => tab.textContent.includes("Option Chain"));
    click(chainTab);
    await flush();
    expect(h.routerReplace).toHaveBeenCalledWith("/market?tab=chain&symbol=BANKNIFTY", { scroll: false });
  });

  it("loads expiry errors with a functional retry", async () => {
    h.expiryReject = { message: "expiry service unavailable" };
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("expiry service unavailable");
    expect(h.expiryCalls).toHaveLength(1);

    h.expiryReject = null;
    click([...container.querySelectorAll("button")].find((button) => button.textContent.includes("Retry")));
    await flush();

    expect(h.expiryCalls).toHaveLength(2);
    expect(container.textContent).not.toContain("expiry service unavailable");
  });

  it("distinguishes a session-status network error from a signed-out user", async () => {
    h.sessionError = { message: "session endpoint unavailable" };
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("session endpoint unavailable");
    expect(container.textContent).toContain("Retry");
    expect(container.textContent).not.toContain("not signed in");
  });

  it("shows the terminal feed session-expiry state on Overview", async () => {
    h.feedSessionExpired = true;
    const { container } = mount();
    await flush();
    expect(container.textContent.toLowerCase()).toContain("session");
    expect(container.textContent.toLowerCase()).toContain("expired");
  });

  it("shows a connection state for a missing feed token instead of an indefinite spinner", async () => {
    h.feedNoBrokerToken = true;
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Connect market data");
    expect(container.textContent).toContain("Open Connections");
  });
});

describe("Market symbol and expiry transitions", () => {
  it("clears the selected expiry when the symbol changes", async () => {
    h.tab = "overview";
    const { container } = mount();
    await flush();
    const banknifty = [...container.querySelectorAll("button")].find((b) => b.textContent === "BANKNIFTY");
    banknifty.click();
    await flush();
    expect(h.expiryCalls).toContain("BANKNIFTY");
  });

  it("uses the latest symbol after rapid changes", async () => {
    h.tab = "overview";
    const { container } = mount();
    await flush();
    const banknifty = [...container.querySelectorAll("button")].find((b) => b.textContent === "BANKNIFTY");
    const finnifty = [...container.querySelectorAll("button")].find((b) => b.textContent === "FINNIFTY");
    banknifty.click();
    finnifty.click();
    await flush();
    expect(h.expiryCalls[h.expiryCalls.length - 1]).toBe("FINNIFTY");
  });

  it("retries expiry fetch using the current symbol", async () => {
    h.tab = "overview";
    h.expiryReject = { message: "expiry service unavailable" };
    const { container } = mount();
    await flush();
    h.expiryReject = null;
    const retry = [...container.querySelectorAll("button")].find((b) => b.textContent.includes("Retry"));
    retry.click();
    await flush();
    expect(h.expiryCalls[h.expiryCalls.length - 1]).toBe("NIFTY");
  });
});
