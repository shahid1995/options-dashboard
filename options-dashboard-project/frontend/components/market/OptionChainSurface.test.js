// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

const h = vi.hoisted(() => {
  const state = {
    loggedIn: true,
    chain: null,
    chainError: null,
    chainSessionExpired: false,
    chainNoBrokerToken: false,
    expiryReject: null,
    expiryHandler: null,
    matrix: null,
    matrixLoading: false,
    matrixError: null,
    matrixSessionExpired: false,
    matrixNoBrokerToken: false,
    matrixEnabled: [],
    chainCalls: [],
    reloadCalls: 0,
    routerPush: null,
  };
  return { state };
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({
    push: (...args) => {
      h.state.routerPush?.(...args);
    },
  }),
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(() => Promise.resolve({ logged_in: h.state.loggedIn })),
  getExpiries: vi.fn((symbol) => {
    if (h.state.expiryHandler) return h.state.expiryHandler(symbol);
    if (h.state.expiryReject) return Promise.reject(h.state.expiryReject);
    return Promise.resolve({ expiries: ["2026-12-29"] });
  }),
  isAuthError: (e) => e?.response?.status === 401,
}));

vi.mock("@/lib/session", () => ({
  captureSessionFromUrl: vi.fn(),
}));

vi.mock("@/lib/useChainFeed", () => ({
  useChainFeed: (symbol, expiry, enabled) => {
    h.state.chainCalls.push([symbol, expiry, enabled]);
    return {
      chain: h.state.chain,
      lastUpdated: null,
      error: h.state.chainError,
      mode: "polling",
      sessionExpired: h.state.chainSessionExpired,
      noBrokerToken: h.state.chainNoBrokerToken,
    };
  },
}));

vi.mock("@/lib/useScenarioMatrix", () => ({
  useScenarioMatrix: (symbol, expiry, enabled) => {
    h.state.matrixEnabled.push(enabled);
    return {
      payload: h.state.matrix,
      loading: h.state.matrixLoading,
      error: h.state.matrixError,
      reload: () => {
        h.state.reloadCalls += 1;
      },
      sessionExpired: h.state.matrixSessionExpired,
      noBrokerToken: h.state.matrixNoBrokerToken,
    };
  },
}));

vi.mock("@/lib/useGexCapture", () => ({
  useGexCapture: () => ({ analytics: null, captureCount: 0, latestSnapshot: null }),
}));

vi.mock("@/components/GexProfileChart", () => ({
  default: () => null,
}));

import OptionChainSurface from "./OptionChainSurface";

function makeChain() {
  return {
    symbol: "NIFTY",
    expiry_date: "2026-12-29",
    underlying_spot_price: 100,
    chain: [
      {
        strike: 100,
        call: {
          oi: 1000,
          chg_oi: 100,
          volume: 500,
          iv: 14,
          delta: 0.5,
          theta: -1,
          vega: 2,
          gamma: 0.01,
          ltp: 12,
        },
        put: {
          oi: 500,
          chg_oi: -50,
          volume: 300,
          iv: 16,
          delta: -0.5,
          theta: -1,
          vega: 2,
          gamma: 0.02,
          ltp: 9,
        },
      },
    ],
  };
}

function resetState(overrides = {}) {
  Object.assign(
    h.state,
    {
      loggedIn: true,
      chain: makeChain(),
      chainError: null,
      chainSessionExpired: false,
      chainNoBrokerToken: false,
      expiryReject: null,
      expiryHandler: null,
      matrix: null,
      matrixLoading: false,
      matrixError: null,
      matrixSessionExpired: false,
      matrixNoBrokerToken: false,
      matrixEnabled: [],
      chainCalls: [],
      reloadCalls: 0,
      routerPush: vi.fn(),
    },
    overrides
  );
}

const mounted = [];

function mount() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(React.createElement(OptionChainSurface));
  });
  mounted.push({ root, container });
  return { container, root };
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
  await act(async () => {
    await Promise.resolve();
  });
}

function unmountAll() {
  while (mounted.length) {
    const { root, container } = mounted.pop();
    act(() => root.unmount());
    container.remove();
  }
}

function click(element) {
  act(() => {
    element.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
}

function findViewButton(container, label) {
  const group = container.querySelector('[role="group"][aria-label="Dashboard view"]');
  if (!group) return null;
  return [...group.querySelectorAll("button")].find((button) => button.textContent === label) || null;
}

function findSymbolButton(container, label) {
  return [...container.querySelectorAll("button")].find((button) => button.textContent === label) || null;
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
  HTMLElement.prototype.scrollIntoView = vi.fn();
  resetState();
});

afterEach(() => {
  unmountAll();
});

describe("Dashboard matrix auth scoping", () => {
  it("keeps the dashboard and view switch when the matrix reports no broker token", async () => {
    resetState({ matrixNoBrokerToken: true });
    const { container } = mount();
    await flush();

    expect(container.querySelector("h1").textContent).toBe("Option Chain");
    expect(container.textContent).not.toContain("No Broker Connected");

    click(findViewButton(container, "Dashboard Analytics"));
    await flush();

    expect(container.querySelector("h1").textContent).toBe("Dashboard Analytics");
    expect(container.textContent).toContain(
      "No broker token is available. Connect Upstox in Settings to load the scenario matrix."
    );
    expect(container.textContent).not.toContain("No Broker Connected");
    expect(findViewButton(container, "Option Chain")).not.toBeNull();
    expect(findViewButton(container, "Dashboard Analytics")).not.toBeNull();
    expect(container.querySelector('[aria-label="Per-strike chain analytics"]')).not.toBeNull();
    expect(container.querySelector('[aria-label="Dashboard summary"]')).not.toBeNull();
    expect(h.state.matrixEnabled.at(-1)).toBe(true);

    const refresh = container.querySelector('button[aria-label="Refresh scenario matrix"]');
    expect(refresh).not.toBeNull();
    expect(refresh.disabled).toBe(false);
    click(refresh);
    expect(h.state.reloadCalls).toBe(1);

    click(findViewButton(container, "Option Chain"));
    await flush();
    expect(container.querySelector("h1").textContent).toBe("Option Chain");
    expect(container.textContent).toContain("WATCHLIST & ALERTS");
    expect(h.state.matrixEnabled.at(-1)).toBe(false);
  });

  it("keeps the dashboard and view switch when the matrix session expires", async () => {
    resetState({ matrixSessionExpired: true });
    const { container } = mount();
    await flush();

    click(findViewButton(container, "Dashboard Analytics"));
    await flush();

    expect(container.querySelector("h1").textContent).toBe("Dashboard Analytics");
    expect(container.textContent).toContain(
      "Broker session expired. Log in again to refresh the scenario matrix."
    );
    expect(container.textContent).not.toContain(
      "Your Upstox session has expired (tokens expire daily at 3:30 AM)."
    );
    expect(findViewButton(container, "Option Chain")).not.toBeNull();
    expect(container.querySelector('[aria-label="Dashboard summary"]')).not.toBeNull();
    expect(container.querySelector('button[aria-label="Refresh scenario matrix"]')).not.toBeNull();
  });

  it("preserves the connection requirement for a chain no-broker state", async () => {
    resetState({ chainNoBrokerToken: true });
    const { container } = mount();
    await flush();

    expect(container.textContent).toContain("No Broker Connected");
    expect(findViewButton(container, "Dashboard Analytics")).toBeNull();
  });

  it("preserves the session-expired screen for a chain session expiry", async () => {
    resetState({ chainSessionExpired: true });
    const { container } = mount();
    await flush();

    expect(container.textContent).toContain(
      "Your Upstox session has expired (tokens expire daily at 3:30 AM)."
    );
    expect(findViewButton(container, "Dashboard Analytics")).toBeNull();
  });

  it("preserves expiry auth handling for missing broker and session expiry", async () => {
    resetState({ expiryReject: { response: { status: 403 } } });
    const first = mount();
    await flush();
    expect(first.container.textContent).toContain("No Broker Connected");
    unmountAll();

    resetState({ expiryReject: { response: { status: 401 } } });
    const second = mount();
    await flush();
    expect(second.container.textContent).toContain(
      "Your Upstox session has expired (tokens expire daily at 3:30 AM)."
    );
  });
});

describe("Dashboard chain/expiry state transitions", () => {
  it("clears the previous expiry in the same update when the symbol changes", async () => {
    const { container } = mount();
    await flush();

    expect(h.state.chainCalls.at(-1)).toEqual(["NIFTY", "2026-12-29", true]);
    h.state.chainCalls.length = 0;

    click(findSymbolButton(container, "BANKNIFTY"));
    // Before the new expiries load, no render may feed the old expiry into
    // the new symbol's chain feed.
    expect(
      h.state.chainCalls.some(([sym, exp]) => sym === "BANKNIFTY" && exp === "2026-12-29")
    ).toBe(false);
    expect(h.state.chainCalls.some(([sym, exp]) => sym === "BANKNIFTY" && exp === null)).toBe(true);

    await flush();
    // Once the new symbol's expiries resolve, the first expiry is used again.
    expect(h.state.chainCalls.at(-1)).toEqual(["BANKNIFTY", "2026-12-29", true]);
  });

  it("ignores expiry responses from a previous symbol", async () => {
    const pending = {};
    h.state.expiryHandler = (symbol) =>
      new Promise((resolve, reject) => {
        pending[symbol] = { resolve, reject };
      });
    const { container } = mount();
    await flush();
    expect(pending.NIFTY).toBeDefined();

    click(findSymbolButton(container, "BANKNIFTY"));
    await flush();
    expect(pending.BANKNIFTY).toBeDefined();
    expect(h.state.chainCalls.at(-1)).toEqual(["BANKNIFTY", null, true]);

    await act(async () => {
      pending.BANKNIFTY.resolve({ expiries: ["2027-01-28"] });
      await Promise.resolve();
    });
    await flush();
    expect(h.state.chainCalls.at(-1)).toEqual(["BANKNIFTY", "2027-01-28", true]);

    await act(async () => {
      pending.NIFTY.resolve({ expiries: ["2026-12-29"] });
      await Promise.resolve();
    });
    await flush();
    expect(h.state.chainCalls.at(-1)).toEqual(["BANKNIFTY", "2027-01-28", true]);
    expect(
      h.state.chainCalls.some(
        ([sym, exp]) => sym === "BANKNIFTY" && exp === "2026-12-29"
      )
    ).toBe(false);
    expect(container.querySelector("select").value).toBe("2027-01-28");
  });

  it("re-centers the ATM strike when returning to the chain view", async () => {
    const { container } = mount();
    await flush();
    expect(HTMLElement.prototype.scrollIntoView).toHaveBeenCalledTimes(1);

    click(findViewButton(container, "Dashboard Analytics"));
    await flush();
    click(findViewButton(container, "Option Chain"));
    await flush();

    expect(HTMLElement.prototype.scrollIntoView).toHaveBeenCalledTimes(2);
  });
});
