// @vitest-environment jsdom
// GEX page refresh lifecycle — single-flight guard and per-endpoint
// error/freshness correctness (PR #233 reviews E and D/F).
//
// - A slow load must not be overlapped by the 60s interval tick: an older
//   response would otherwise overwrite newer data and its freshness timestamp.
// - A successful endpoint updates only its own data and clears only its own
//   error; a failed endpoint keeps its previous data and records its error.
// - Freshness advances only when a fresh, valid result arrived, and partial
//   endpoint failures are indicated separately from freshness.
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

// A rejected promise whose rejection is already observed test-side, mirroring
// an axios timeout rejection reaching the page's per-endpoint catch.
function rejected(message) {
  const promise = Promise.reject(new Error(message));
  promise.catch(() => {});
  return promise;
}

const panelData = vi.hoisted(() => ({
  history: undefined,
  regime: undefined,
  flip: undefined,
  walls: undefined,
  quality: undefined,
}));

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

// Capture the props the page hands to each heavy panel without rendering it.
vi.mock("@/components/GexHistoryChart", () => ({
  default: ({ data }) => { panelData.history = data; return null; },
}));
vi.mock("@/components/GexRegimeTimeline", () => ({
  default: ({ data }) => { panelData.regime = data; return null; },
}));
vi.mock("@/components/GexWallTracker", () => ({
  default: ({ data }) => { panelData.walls = data; return null; },
}));
vi.mock("@/components/GexFlipPanel", () => ({
  default: ({ data }) => { panelData.flip = data; return null; },
}));
vi.mock("@/components/GexDataQualityPanel", () => ({
  default: ({ quality }) => { panelData.quality = quality; return null; },
}));
vi.mock("@/components/GexCapturedSnapshotsPanel", () => ({ default: () => null }));
vi.mock("@/components/app/styles", () => ({
  AppPanel: {},
  SectionTitle: {},
}));
vi.mock("@/lib/gexFormatting", () => ({ fmtGex: (v) => String(v) }));

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  panelData.history = undefined;
  panelData.regime = undefined;
  panelData.flip = undefined;
  panelData.walls = undefined;
  panelData.quality = undefined;
  api.isAuthError.mockReturnValue(false);
  api.getGexHistory.mockReturnValue(Promise.resolve({
    timestamps: [{ netGex: "h-default", instrumentCount: 1, strikeCount: 2, spot: 100 }],
  }));
  api.getGexRegime.mockReturnValue(Promise.resolve({ regimes: [{ regime: "POSITIVE_GAMMA", netGex: 100 }] }));
  api.getGexFlip.mockReturnValue(Promise.resolve({ flips: [{ id: "f-default" }] }));
  api.getGexWalls.mockReturnValue(Promise.resolve({ walls: [{ id: "w-default" }] }));
  api.getGexDataQuality.mockReturnValue(Promise.resolve({ quality: { score: 99 } }));
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  Object.defineProperty(document, "hidden", { configurable: true, value: false });
});

afterEach(() => {
  vi.useRealTimers();
  document.body.innerHTML = "";
});

async function mountPage() {
  const { default: GexPage } = await import("./page");
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(React.createElement(GexPage)); });
  return { root, container };
}

// Resolve the auth status promise, let the effect start, and flush the
// initial load's resolved/rejected endpoint promises.
async function mountAndSettle() {
  const mounted = await mountPage();
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  return mounted;
}

async function openTab(container, label) {
  const button = [...container.querySelectorAll("button")]
    .find((candidate) => candidate.textContent === label);
  expect(button, "tab " + label + " should exist").toBeTruthy();
  await act(async () => { button.click(); });
}

function freshnessLabel(container) {
  return container.querySelector('[data-testid="gex-freshness"]')?.textContent || null;
}

function failureIndicator(container) {
  return container.querySelector('[data-testid="gex-failure-indicator"]');
}

describe("GEX page refresh — single-flight", () => {
  it("never runs two refreshes at once and skips the tick while one is pending", async () => {
    const hist = deferred();
    api.getGexHistory.mockReturnValue(hist.promise);

    const { root, container } = await mountPage();
    // Auth check resolves, then the effect starts the initial load and awaits
    // the still-pending history request.
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    const callsBefore = api.getGexHistory.mock.calls.length;
    expect(callsBefore).toBeGreaterThanOrEqual(1);

    // While the initial load is pending, advance past the 60s interval.
    await act(async () => { await vi.advanceTimersByTimeAsync(120000); });

    // The interval fired twice, but the in-flight guard kept only one load.
    expect(api.getGexHistory.mock.calls.length).toBe(callsBefore);

    // Finish the initial load; the single response is applied normally.
    hist.resolve({ timestamps: [{ netGex: "single-flight", instrumentCount: 1, strikeCount: 1, spot: 1 }] });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(api.getGexHistory.mock.calls.length).toBe(callsBefore);
    expect(freshnessLabel(container)).toBe("LIVE");
    act(() => { root.unmount(); });
  });

  it("a failed refresh does not stop later refreshes", async () => {
    api.getGexHistory
      .mockReturnValueOnce(rejected("boom"))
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

describe("GEX page refresh — per-endpoint errors and freshness", () => {
  it("shows LIVE freshness, no failure badge, and endpoint data after a clean load", async () => {
    const { root, container } = await mountAndSettle();

    expect(freshnessLabel(container)).toBe("LIVE");
    expect(failureIndicator(container)).toBeNull();

    await openTab(container, "Historical GEX");
    expect(container.textContent).not.toContain("Unable to load GEX data");
    expect(panelData.history).toEqual({
      timestamps: [{ netGex: "h-default", instrumentCount: 1, strikeCount: 2, spot: 100 }],
    });

    await openTab(container, "Regime");
    expect(panelData.regime).toEqual({ regimes: [{ regime: "POSITIVE_GAMMA", netGex: 100 }] });
    await openTab(container, "Gamma Walls");
    expect(panelData.walls).toEqual({ walls: [{ id: "w-default" }] });
    await openTab(container, "Gamma Flip");
    expect(panelData.flip).toEqual({ flips: [{ id: "f-default" }] });
    await openTab(container, "Data Quality");
    expect(panelData.quality).toEqual({ quality: { score: 99 } });
    act(() => { root.unmount(); });
  });

  it("keeps successful data on a partial timeout, marks it partial, and clears only the recovered endpoint error", async () => {
    api.getGexHistory
      .mockReturnValueOnce(rejected("timeout of 30000ms exceeded (history)"))
      .mockReturnValue(Promise.resolve({
        timestamps: [{ netGex: "h-recovered", instrumentCount: 1, strikeCount: 2, spot: 100 }],
      }));
    api.getGexRegime.mockReturnValue(rejected("timeout of 30000ms exceeded (regime)"));

    const { root, container } = await mountAndSettle();

    // Three endpoints succeeded, two timed out: freshness is valid for the
    // successful data, and the partial failure is indicated separately.
    expect(freshnessLabel(container)).toBe("LIVE");
    expect(failureIndicator(container).textContent).toContain("PARTIAL DATA");
    expect(failureIndicator(container).textContent).toContain("2/5");

    await openTab(container, "Data Quality");
    expect(panelData.quality).toEqual({ quality: { score: 99 } });
    await openTab(container, "Historical GEX");
    expect(container.textContent).toContain("Unable to load GEX data");
    expect(container.textContent).toContain("timeout of 30000ms exceeded (history)");
    expect(panelData.history).toBeUndefined();

    // Next 60s refresh: history recovers, regime still times out.
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });

    expect(freshnessLabel(container)).toBe("LIVE");
    expect(failureIndicator(container).textContent).toContain("PARTIAL DATA");
    expect(failureIndicator(container).textContent).toContain("1/5");
    // Only the recovered endpoint's error is cleared; its fresh data shows.
    expect(container.textContent).not.toContain("timeout of 30000ms exceeded (history)");
    expect(panelData.history).toEqual({
      timestamps: [{ netGex: "h-recovered", instrumentCount: 1, strikeCount: 2, spot: 100 }],
    });

    // The still-failing endpoint keeps its own error.
    await openTab(container, "Regime");
    expect(container.textContent).toContain("Unable to load GEX data");
    expect(container.textContent).toContain("timeout of 30000ms exceeded (regime)");
    act(() => { root.unmount(); });
  });

  it("preserves previous valid data and does not mark freshness live when every refresh endpoint fails", async () => {
    api.getGexHistory.mockReturnValue(Promise.resolve({
      timestamps: [{ netGex: "12345-PRESERVED", instrumentCount: 1, strikeCount: 2, spot: 100 }],
    }));

    const { root, container } = await mountAndSettle();
    expect(freshnessLabel(container)).toBe("LIVE");
    expect(container.textContent).toContain("12345-PRESERVED");

    await openTab(container, "Historical GEX");
    expect(panelData.history).toEqual({
      timestamps: [{ netGex: "12345-PRESERVED", instrumentCount: 1, strikeCount: 2, spot: 100 }],
    });

    // Every endpoint times out on the next refresh.
    api.getGexHistory.mockReturnValue(rejected("history timeout"));
    api.getGexRegime.mockReturnValue(rejected("regime timeout"));
    api.getGexFlip.mockReturnValue(rejected("flip timeout"));
    api.getGexWalls.mockReturnValue(rejected("walls timeout"));
    api.getGexDataQuality.mockReturnValue(rejected("quality timeout"));

    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });

    expect(failureIndicator(container).textContent).toContain("REFRESH FAILED");
    expect(failureIndicator(container).textContent).toContain("5/5");
    // Freshness was NOT advanced by the failed refresh (60s have elapsed).
    expect(freshnessLabel(container)).not.toBe("LIVE");
    expect(freshnessLabel(container)).toContain("UPDATED");
    // The failed tab shows its own error.
    expect(container.textContent).toContain("Unable to load GEX data");
    expect(container.textContent).toContain("history timeout");

    // The overview still renders the last valid data instead of empty cards.
    await openTab(container, "Overview");
    expect(container.textContent).toContain("12345-PRESERVED");
    expect(panelData.history).toEqual({
      timestamps: [{ netGex: "12345-PRESERVED", instrumentCount: 1, strikeCount: 2, spot: 100 }],
    });
    act(() => { root.unmount(); });
  });

  it("does not mark an all-failed initial load as LIVE and recovers on a later refresh without remounting", async () => {
    api.getGexHistory.mockReturnValueOnce(rejected("initial history timeout"));
    api.getGexRegime.mockReturnValueOnce(rejected("initial regime timeout"));
    api.getGexFlip.mockReturnValueOnce(rejected("initial flip timeout"));
    api.getGexWalls.mockReturnValueOnce(rejected("initial walls timeout"));
    api.getGexDataQuality.mockReturnValueOnce(rejected("initial quality timeout"));

    const { root, container } = await mountAndSettle();

    expect(freshnessLabel(container)).toBe("NO DATA");
    expect(failureIndicator(container).textContent).toContain("REFRESH FAILED");
    expect(failureIndicator(container).textContent).toContain("5/5");

    await openTab(container, "Historical GEX");
    expect(container.textContent).toContain("Unable to load GEX data");
    expect(container.textContent).toContain("initial history timeout");
    expect(panelData.history).toBeUndefined();

    // The next 60s refresh succeeds for every endpoint (default mocks).
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });

    expect(freshnessLabel(container)).toBe("LIVE");
    expect(failureIndicator(container)).toBeNull();
    expect(container.textContent).not.toContain("Unable to load GEX data");
    expect(panelData.history).toEqual({
      timestamps: [{ netGex: "h-default", instrumentCount: 1, strikeCount: 2, spot: 100 }],
    });
    act(() => { root.unmount(); });
  });
});
