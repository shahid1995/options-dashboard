// @vitest-environment jsdom
// GEX page refresh lifecycle — single-flight guard (PR #233 review E).
//
// A slow initial load must not be overlapped by the 60s interval tick: an older
// response would otherwise overwrite newer data and its freshness timestamp.
// The guard makes only one refresh in flight at a time; the tick is skipped
// while a load is pending.
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

// Deferred response helper so a load can outlive the interval.
function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const api = {
  getGexHistory: vi.fn(),
  getGexRegime: vi.fn(),
  getGexFlip: vi.fn(),
  getGexWalls: vi.fn(),
  getGexDataQuality: vi.fn(),
  isAuthError: vi.fn(() => false),
};

vi.mock("@/lib/api", () => ({
  getStatus: () => Promise.resolve({ logged_in: true }),
  getGexHistory: (...a) => api.getGexHistory(...a),
  getGexRegime: (...a) => api.getGexRegime(...a),
  getGexFlip: (...a) => api.getGexFlip(...a),
  getGexWalls: (...a) => api.getGexWalls(...a),
  getGexDataQuality: (...a) => api.getGexDataQuality(...a),
  isAuthError: (...a) => api.isAuthError(...a),
}));

vi.mock("@/lib/ui", () => ({
  C: { surface: "#000", surface2: "#111", border: "#222", text: "#fff", muted: "#999", faint: "#666", green: "#0f0", gold: "#fc0", red: "#f00", info: "#0ff" },
  fmtIN: (n) => String(n),
  useIsMobile: () => false,
}));

// Heavy child panels are irrelevant to the refresh lifecycle.
vi.mock("@/components/GexHistoryChart", () => ({ default: () => null }));
vi.mock("@/components/GexRegimeTimeline", () => ({ default: () => null }));
vi.mock("@/components/GexWallTracker", () => ({ default: () => null }));
vi.mock("@/components/GexFlipPanel", () => ({ default: () => null }));
vi.mock("@/components/GexDataQualityPanel", () => ({ default: () => null }));
vi.mock("@/components/GexCapturedSnapshotsPanel", () => ({ default: () => null }));
vi.mock("@/components/app/styles", () => ({
  AppPanel: {},
  SectionTitle: {},
}));
vi.mock("@/lib/gexFormatting", () => ({ fmtGex: (v) => String(v) }));

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  api.getGexHistory.mockReturnValue(Promise.resolve({ history: [] }));
  api.getGexRegime.mockReturnValue(Promise.resolve({ regime: null }));
  api.getGexFlip.mockReturnValue(Promise.resolve({ flip: null }));
  api.getGexWalls.mockReturnValue(Promise.resolve({ walls: null }));
  api.getGexDataQuality.mockReturnValue(Promise.resolve({ quality: null }));
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  Object.defineProperty(document, "hidden", { configurable: true, value: false });
});

afterEach(() => {
  vi.useRealTimers();
  document.body.innerHTML = "";
});

async function flush() {
  // Let queued promise resolutions run.
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

async function mountPage() {
  const { default: GexPage } = await import("./page");
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(React.createElement(GexPage)); });
  return { root, container };
}

describe("GEX page refresh — single-flight", () => {
  it("never runs two refreshes at once and skips the tick while one is pending", async () => {
    const hist = deferred();
    api.getGexHistory.mockReturnValue(hist.promise);
    api.getGexRegime.mockReturnValue(Promise.resolve({ regime: null }));
    api.getGexFlip.mockReturnValue(Promise.resolve({ flip: null }));
    api.getGexWalls.mockReturnValue(Promise.resolve({ walls: null }));
    api.getGexDataQuality.mockReturnValue(Promise.resolve({ quality: null }));

    const { root } = await mountPage();
    // Auth check resolves -> loggedIn true -> effect starts the initial load.
    const statusResponse = { logged_in: true };
    // Simulate the login effect by firing the timer for the auth promise.
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    const callsBefore = api.getGexHistory.mock.calls.length;

    // While the initial load is pending, advance past the 60s interval.
    await act(async () => { await vi.advanceTimersByTimeAsync(120000); });

    // The interval fired twice, but the in-flight guard kept only one load.
    expect(api.getGexHistory.mock.calls.length).toBe(callsBefore);

    // Finish the initial load.
    hist.resolve({ history: [] });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(api.getGexHistory.mock.calls.length).toBeGreaterThanOrEqual(1);
    act(() => { root.unmount(); });
  });

  it("a failed refresh does not stop later refreshes", async () => {
    const failed = Promise.reject(new Error("boom"));
    failed.catch(() => {}); // observed by the page's per-fetch catch; suppress test-side notice
    api.getGexHistory
      .mockReturnValueOnce(failed)
      .mockReturnValue(Promise.resolve({ history: [] }));

    const { root } = await mountPage();
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    // After the first load (which failed on history), a later interval tick
    // must be able to start a new refresh.
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
    expect(api.getGexHistory.mock.calls.length).toBeGreaterThanOrEqual(2);
    act(() => { root.unmount(); });
  });
});
