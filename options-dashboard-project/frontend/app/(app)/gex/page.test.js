// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";
import { createMounter, stubMatchMedia } from "@/test/appTestUtils";

const h = vi.hoisted(() => {
  const state = {
    loggedIn: true,
    statusError: null,
    history: { timestamps: [] },
    historyError: null,
    regime: { regimes: [] },
  };
  return { state };
});

vi.mock("next/navigation", () => ({
  usePathname: () => "/gex",
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(() => h.state.statusError ? Promise.reject(h.state.statusError) : Promise.resolve({ logged_in: h.state.loggedIn })),
  getGexHistory: vi.fn(() => h.state.historyError ? Promise.reject({ message: h.state.historyError }) : Promise.resolve(h.state.history)),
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

const { mount, flush, unmountAll } = createMounter(GexPage);

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia();
  h.state.loggedIn = true;
  h.state.history = { timestamps: [] };
  h.state.historyError = null;
  h.state.statusError = null;
  h.state.regime = { regimes: [] };
});
afterEach(() => {
  unmountAll();
  vi.useRealTimers();
});

describe("GEX Intelligence polling lifecycle", () => {
  it("creates the 60s auto-refresh interval at the effect level and clears it on unmount", async () => {
    vi.useFakeTimers();
    const handles = [];
    const setIntervalSpy = vi.spyOn(globalThis, "setInterval").mockImplementation((cb, delay) => {
      const handle = delay;
      handles.push(handle);
      return handle;
    });
    const cleared = [];
    const clearIntervalSpy = vi.spyOn(globalThis, "clearInterval").mockImplementation((h) => {
      cleared.push(h);
    });

    const { root } = mount();
    await flush();

    // One server refresh interval and one lightweight freshness-age ticker.
    const delays = setIntervalSpy.mock.calls.map((call) => call[1]);
    expect(delays).toContain(60000);
    expect(delays).toContain(15000);
    expect(delays.filter((delay) => delay === 60000)).toHaveLength(1);
    expect(delays.filter((delay) => delay === 15000)).toHaveLength(1);

    act(() => root.unmount());
    // Both registered interval handles must be cleared on unmount.
    expect(cleared).toEqual(expect.arrayContaining(handles));
    expect(cleared.length).toBeGreaterThanOrEqual(handles.length);

    setIntervalSpy.mockRestore();
    clearIntervalSpy.mockRestore();
  });

  it("surfaces failed GEX feeds on the overview without claiming a fresh successful refresh", async () => {
    h.state.historyError = "history endpoint unavailable";
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Some GEX data sources did not refresh");
    expect(container.textContent).toContain("history: history endpoint unavailable");
    expect(container.textContent).toContain("last successful fetch");
    expect(container.textContent).not.toMatch(/\\bLIVE\\b/);
  });

  it("clears a source warning after that source succeeds on the next refresh", async () => {
    vi.useFakeTimers();
    h.state.historyError = "history endpoint unavailable";
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("history: history endpoint unavailable");

    h.state.historyError = null;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });
    await flush();

    expect(container.textContent).not.toContain("history: history endpoint unavailable");
    expect(container.textContent).not.toContain("Some GEX data sources did not refresh");
  });

  it("shows a retriable error when session status cannot be verified", async () => {
    h.state.statusError = { message: "session check unavailable" };
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("session check unavailable");
    expect(container.textContent).toContain("Retry");
    expect(container.textContent).not.toContain("Please log in");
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
