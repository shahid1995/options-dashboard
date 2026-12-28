// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

const h = vi.hoisted(() => {
  const state = { loggedIn: true, history: { timestamps: [] }, regime: { regimes: [] } };
  return { state };
});

vi.mock("next/navigation", () => ({
  usePathname: () => "/gex",
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(() => Promise.resolve({ logged_in: h.state.loggedIn })),
  getGexHistory: vi.fn(() => Promise.resolve(h.state.history)),
  getGexRegime: vi.fn(() => Promise.resolve(h.state.regime)),
  getGexFlip: vi.fn(() => Promise.resolve({ flips: [] })),
  getGexWalls: vi.fn(() => Promise.resolve({ walls: [] })),
  getGexDataQuality: vi.fn(() => Promise.resolve({})),
  isAuthError: (e) => e?.response?.status === 401,
}));

vi.mock("@/components/GexHistoryChart", () => ({ default: () => null }));
vi.mock("@/components/GexRegimeTimeline", () => ({ default: () => null }));
vi.mock("@/components/GexWallTracker", () => ({ default: () => null }));
vi.mock("@/components/GexFlipPanel", () => ({ default: () => null }));
vi.mock("@/components/GexDataQualityPanel", () => ({ default: () => null }));
vi.mock("@/components/GexCapturedSnapshotsPanel", () => ({ default: () => null }));

import GexPage from "./page";

const mounted = [];
function mount() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => root.render(React.createElement(GexPage)));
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

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  window.matchMedia = vi.fn().mockImplementation((q) => ({
    matches: false,
    media: q,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }));
  h.state.loggedIn = true;
  h.state.history = { timestamps: [] };
  h.state.regime = { regimes: [] };
});
afterEach(() => {
  unmountAll();
  vi.useRealTimers();
});

describe("GEX Intelligence polling lifecycle", () => {
  it("creates the 60s auto-refresh interval at the effect level and clears it on unmount", async () => {
    vi.useFakeTimers();
    const setIntervalSpy = vi.spyOn(globalThis, "setInterval");
    const clearIntervalSpy = vi.spyOn(globalThis, "clearInterval");

    const { root } = mount();
    await flush();

    // Exactly one interval created for the mounted, signed-in page.
    expect(setIntervalSpy).toHaveBeenCalledTimes(1);
    expect(setIntervalSpy.mock.calls[0][1]).toBe(60000);

    act(() => root.unmount());
    // The interval must be cleared on unmount — previously the cleanup returned
    // from inside the async fetch function was never registered.
    expect(clearIntervalSpy).toHaveBeenCalled();

    setIntervalSpy.mockRestore();
    clearIntervalSpy.mockRestore();
  });

  it("does not label a client fetch timestamp as LIVE", async () => {
    const { container } = mount();
    await flush();
    expect(container.textContent).not.toMatch(/\bLIVE\b/);
  });

  it("states the canonical GEX convention and that it is not a trading signal", async () => {
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("raw_gex");
    expect(container.textContent.toLowerCase()).toContain("not trading signals");
  });
});
