// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, stubMatchMedia, click } from "@/test/appTestUtils";

const h = vi.hoisted(() => ({
  tab: "overview",
  search: null,
  routerReplace: vi.fn(),
  expiryReject: null,
  expiryRejectBySymbol: {},
  deferredExpiries: {},
  expiriesBySymbol: null,
  expiryCalls: [],
  chainFeedCalls: [],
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
    const reject = h.expiryRejectBySymbol[symbol] ?? h.expiryReject;
    if (reject) return Promise.reject(reject);
    const pending = h.deferredExpiries[symbol];
    if (pending) return pending.promise;
    const expiries = h.expiriesBySymbol?.[symbol] ?? ["2026-12-31"];
    return Promise.resolve({ expiries });
  }),
  isAuthError: (error) => error?.response?.status === 401,
}));

vi.mock("@/lib/session", () => ({ captureSessionFromUrl: vi.fn() }));
vi.mock("@/components/MarketStatusProvider", () => ({
  useMarketStatus: () => ({ status: "closed", marketStatus: { status: "closed" } }),
}));
vi.mock("@/lib/useChainFeed", () => ({
  useChainFeed: (...args) => {
    h.chainFeedCalls.push(args);
    return {
      chain: null,
      lastUpdated: null,
      error: null,
      mode: "polling",
      sessionExpired: h.feedSessionExpired,
      noBrokerToken: h.feedNoBrokerToken,
    };
  },
}));
vi.mock("@/components/market/OptionChainSurface", () => ({
  default: ({ panel, symbol, onSymbolChange }) => (
    <div data-testid="option-chain" data-panel={panel} data-symbol={symbol}>
      <button type="button" onClick={() => onSymbolChange?.("BANKNIFTY")}>Change instrument</button>
    </div>
  ),
}));

import MarketExplorerPage from "./page";
import * as api from "@/lib/api";

const { mount, flush, unmountAll } = createMounter(MarketExplorerPage);

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function symbolButton(container, symbol) {
  return [...container.querySelectorAll("button")].find((button) => button.textContent.trim() === symbol);
}

function expirySelectValue(container) {
  return container.querySelector("#me-expiry")?.value ?? null;
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia();
  h.tab = "overview";
  h.search = null;
  h.routerReplace = vi.fn();
  h.expiryReject = null;
  h.expiryRejectBySymbol = {};
  h.deferredExpiries = {};
  h.expiriesBySymbol = null;
  h.expiryCalls = [];
  h.chainFeedCalls = [];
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

  it("shows replacement guidance when the Analytics Token is invalid", async () => {
    h.expiryReject = {
      response: {
        status: 403,
        data: { detail: "Market-data token is invalid or expired. Replace the Analytics Token in Connections." },
      },
      message: "Market-data token is invalid or expired.",
    };
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Replace market data token");
    expect(container.textContent).toContain("Replace the Analytics Token in Connections.");
    expect(container.textContent).toContain("Open Connections");
  });
});

describe("Market symbol and expiry transitions", () => {
  it("clears the previous expiry and never reuses it for the new symbol", async () => {
    h.tab = "overview";
    h.expiriesBySymbol = {
      NIFTY: ["2026-12-31"],
      BANKNIFTY: ["2027-01-28"],
      FINNIFTY: ["2027-02-25"],
    };
    const bankExpiries = deferred();
    h.deferredExpiries = { BANKNIFTY: bankExpiries };
    const { container } = mount();
    await flush();

    expect(expirySelectValue(container)).toBe("2026-12-31");
    expect(h.chainFeedCalls).toContainEqual(["NIFTY", "2026-12-31", true]);

    click(symbolButton(container, "BANKNIFTY"));
    await flush();

    expect(api.getExpiries).toHaveBeenCalledWith("BANKNIFTY");
    expect(expirySelectValue(container)).toBe("");
    expect(
      h.chainFeedCalls.some(([symbol, expiry, enabled]) => symbol === "BANKNIFTY" && expiry === "2026-12-31" && enabled)
    ).toBe(false);

    bankExpiries.resolve({ expiries: ["2027-01-28"] });
    await flush();

    expect(expirySelectValue(container)).toBe("2027-01-28");
    expect(h.chainFeedCalls).toContainEqual(["BANKNIFTY", "2027-01-28", true]);
  });

  it("ignores late expiry responses from symbols that were superseded", async () => {
    h.tab = "overview";
    h.expiriesBySymbol = {
      NIFTY: ["2026-12-31"],
      BANKNIFTY: ["2027-01-28"],
      FINNIFTY: ["2027-02-25"],
    };
    const niftyExpiries = deferred();
    const bankExpiries = deferred();
    const finniftyExpiries = deferred();
    h.deferredExpiries = {
      NIFTY: niftyExpiries,
      BANKNIFTY: bankExpiries,
      FINNIFTY: finniftyExpiries,
    };
    const { container } = mount();
    await flush();

    click(symbolButton(container, "BANKNIFTY"));
    await flush();
    click(symbolButton(container, "FINNIFTY"));
    await flush();

    expect(api.getExpiries).toHaveBeenCalledWith("BANKNIFTY");
    expect(api.getExpiries).toHaveBeenCalledWith("FINNIFTY");

    finniftyExpiries.resolve({ expiries: ["2027-02-25"] });
    await flush();
    expect(expirySelectValue(container)).toBe("2027-02-25");
    expect(h.chainFeedCalls).toContainEqual(["FINNIFTY", "2027-02-25", true]);

    // Resolve the obsolete requests last: they must not overwrite the state.
    bankExpiries.resolve({ expiries: ["2027-01-28"] });
    niftyExpiries.resolve({ expiries: ["2026-12-31"] });
    await flush();

    expect(expirySelectValue(container)).toBe("2027-02-25");
    expect(container.textContent).toContain("FINNIFTY");
    expect(
      h.chainFeedCalls.some(
        ([symbol, expiry, enabled]) =>
          enabled &&
          ((symbol === "NIFTY" && expiry === "2026-12-31") ||
            (symbol === "BANKNIFTY" && expiry === "2027-01-28"))
      )
    ).toBe(false);
  });

  it("clears parent expiry when the symbol changes from Option Chain and returns to Overview", async () => {
    h.tab = "overview";
    h.expiriesBySymbol = {
      NIFTY: ["2026-12-31"],
      BANKNIFTY: ["2027-01-28"],
    };
    const bankExpiries = deferred();
    h.deferredExpiries = { BANKNIFTY: bankExpiries };
    const { container } = mount();
    await flush();

    expect(expirySelectValue(container)).toBe("2026-12-31");

    const chainTab = [...container.querySelectorAll("[role=\"tab\"]")].find((tab) =>
      tab.textContent.includes("Option Chain")
    );
    click(chainTab);
    await flush();

    const changeInstrument = [...container.querySelectorAll("button")].find(
      (button) => button.textContent.trim() === "Change instrument"
    );
    click(changeInstrument);
    await flush();

    // The parent expiry must not survive the instrument change while the
    // chain view is open; the old expiry select is also gone from Overview.
    expect(container.querySelector("#me-expiry")).toBeNull();

    const overviewTab = [...container.querySelectorAll("[role=\"tab\"]")].find((tab) =>
      tab.textContent.trim() === "Overview"
    );
    click(overviewTab);
    await flush();

    expect(api.getExpiries).toHaveBeenCalledWith("BANKNIFTY");
    expect(expirySelectValue(container)).toBe("");
    expect(
      h.chainFeedCalls.some(
        ([symbol, expiry, enabled]) =>
          symbol === "BANKNIFTY" && expiry === "2026-12-31" && enabled
      )
    ).toBe(false);

    bankExpiries.resolve({ expiries: ["2027-01-28"] });
    await flush();

    expect(expirySelectValue(container)).toBe("2027-01-28");
    expect(h.chainFeedCalls).toContainEqual(["BANKNIFTY", "2027-01-28", true]);
  });

  it("retries expiry fetch using the currently selected symbol, not the default", async () => {
    h.tab = "overview";
    h.expiriesBySymbol = { NIFTY: ["2026-12-31"], BANKNIFTY: ["2027-01-28"] };
    h.expiryRejectBySymbol = { BANKNIFTY: { message: "expiry service unavailable" } };
    const { container } = mount();
    await flush();

    click(symbolButton(container, "BANKNIFTY"));
    await flush();
    expect(api.getExpiries).toHaveBeenCalledWith("BANKNIFTY");
    expect(container.textContent).toContain("expiry service unavailable");

    h.expiryRejectBySymbol = {};
    const retry = [...container.querySelectorAll("button")].find((b) => b.textContent.includes("Retry"));
    click(retry);
    await flush();

    expect(api.getExpiries.mock.calls.filter(([symbol]) => symbol === "BANKNIFTY")).toHaveLength(2);
    expect(api.getExpiries.mock.calls[api.getExpiries.mock.calls.length - 1][0]).toBe("BANKNIFTY");
    expect(expirySelectValue(container)).toBe("2027-01-28");
    expect(h.chainFeedCalls).toContainEqual(["BANKNIFTY", "2027-01-28", true]);
  });
});
