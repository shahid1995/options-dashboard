// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React, { useEffect } from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

vi.mock("@/lib/gexPersistence", () => ({
  loadSnapshots: vi.fn(() => Promise.resolve([])),
  saveSnapshot: vi.fn(() => Promise.resolve({ ok: true })),
}));

import { useGexCapture } from "@/lib/useGexCapture";
import { loadSnapshots, saveSnapshot } from "@/lib/gexPersistence";

function makeChain(overrides = {}) {
  return {
    symbol: "NIFTY",
    expiry_date: "2026-12-31",
    underlying_spot_price: 25123.45,
    chain: [
      {
        strike: 25000,
        call: { oi: 1000, iv: 14, gamma: 0.01 },
        put: { oi: 500, iv: 16, gamma: 0.02 },
      },
    ],
    ...overrides,
  };
}

function makeHistoryRecord({ symbol = "NIFTY", expiry = "2026-12-31", netGex = 111, capturedAt = "2026-12-31T09:15:00.000Z" } = {}) {
  return {
    symbol,
    expiry,
    capturedAt,
    netGex,
    spot: 25123.45,
    strikeData: [],
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function Harness({
  chain = null,
  symbol = "NIFTY",
  expiry = null,
  loadHistory = false,
  persistToBackend = false,
  captureIntervalMs = 0,
  bufferSize = 50,
  onState,
}) {
  const state = useGexCapture(chain, {
    symbol,
    expiry,
    loadHistory,
    persistToBackend,
    captureIntervalMs,
    bufferSize,
    enableSweep: false,
  });
  useEffect(() => {
    onState(state);
  });
  return null;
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

function render(root, props) {
  act(() => {
    root.render(<Harness {...props} />);
  });
}

describe("useGexCapture instrument identity and history scoping", () => {
  let container;
  let root;
  let state;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.appendChild(container);
    vi.clearAllMocks();
    loadSnapshots.mockResolvedValue([]);
    saveSnapshot.mockResolvedValue({ ok: true });
    state = null;
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    container.remove();
  });

  it("captures a valid payload with the canonical snapshot shape", async () => {
    render(root, {
      chain: makeChain(),
      symbol: "NIFTY",
      expiry: "2026-12-31",
      persistToBackend: true,
      onState: (next) => (state = next),
    });
    await flush();

    expect(state.latestSnapshot).not.toBeNull();
    expect(state.latestSnapshot.symbol).toBe("NIFTY");
    expect(state.latestSnapshot.expiry).toBe("2026-12-31");
    expect(state.latestSnapshot.capturedAt).toEqual(expect.any(String));
    expect(Number.isFinite(state.latestSnapshot.netGex)).toBe(true);
    expect(saveSnapshot).toHaveBeenCalledWith(
      expect.objectContaining({ symbol: "NIFTY", expiry: "2026-12-31" })
    );
  });

  it("rejects the previous expiry payload during an expiry-only transition", async () => {
    const chain = makeChain();
    render(root, {
      chain,
      symbol: "NIFTY",
      expiry: "2026-12-31",
      persistToBackend: true,
      onState: (next) => (state = next),
    });
    await flush();
    expect(state.latestSnapshot?.expiry).toBe("2026-12-31");
    saveSnapshot.mockClear();

    // The chain hook clears its payload in an effect, so this render still
    // receives the previous expiry's chain while the selection is already new.
    render(root, {
      chain,
      symbol: "NIFTY",
      expiry: "2027-01-29",
      persistToBackend: true,
      onState: (next) => (state = next),
    });
    await flush();

    expect(state.latestSnapshot).toBeNull();
    expect(state.buffer?.getAll() ?? []).toEqual([]);
    expect(saveSnapshot).not.toHaveBeenCalled();
  });

  it("rejects the previous symbol payload during a symbol-only transition", async () => {
    const chain = makeChain();
    render(root, {
      chain,
      symbol: "NIFTY",
      expiry: "2026-12-31",
      persistToBackend: true,
      onState: (next) => (state = next),
    });
    await flush();
    expect(state.latestSnapshot?.symbol).toBe("NIFTY");
    saveSnapshot.mockClear();

    render(root, {
      chain,
      symbol: "BANKNIFTY",
      expiry: "2026-12-31",
      persistToBackend: true,
      onState: (next) => (state = next),
    });
    await flush();

    expect(state.latestSnapshot).toBeNull();
    expect(state.buffer?.getAll() ?? []).toEqual([]);
    expect(saveSnapshot).not.toHaveBeenCalled();
  });

  it("rejects stale payloads through rapid symbol and expiry changes, then accepts the current payload", async () => {
    const oldChain = makeChain();
    render(root, {
      chain: oldChain,
      symbol: "NIFTY",
      expiry: "2026-12-31",
      onState: (next) => (state = next),
    });
    await flush();
    saveSnapshot.mockClear();

    render(root, {
      chain: oldChain,
      symbol: "BANKNIFTY",
      expiry: "2027-01-29",
      persistToBackend: true,
      onState: (next) => (state = next),
    });
    await flush();
    expect(state.latestSnapshot).toBeNull();

    render(root, {
      chain: oldChain,
      symbol: "FINNIFTY",
      expiry: "2027-02-26",
      persistToBackend: true,
      onState: (next) => (state = next),
    });
    await flush();
    expect(state.latestSnapshot).toBeNull();
    expect(saveSnapshot).not.toHaveBeenCalled();

    const currentChain = makeChain({ symbol: "FINNIFTY", expiry_date: "2027-02-26" });
    render(root, {
      chain: currentChain,
      symbol: "FINNIFTY",
      expiry: "2027-02-26",
      persistToBackend: true,
      onState: (next) => (state = next),
    });
    await flush();

    expect(state.latestSnapshot?.symbol).toBe("FINNIFTY");
    expect(state.latestSnapshot?.expiry).toBe("2027-02-26");
    expect(saveSnapshot).toHaveBeenCalledTimes(1);
    expect(saveSnapshot).toHaveBeenCalledWith(
      expect.objectContaining({ symbol: "FINNIFTY", expiry: "2027-02-26" })
    );
  });

  it("passes the selected expiry to history and rejects records from another expiry or symbol", async () => {
    const oldRequest = deferred();
    const newRequest = deferred();
    loadSnapshots.mockImplementation((symbol, options) => {
      if (options.expiry === "2026-12-31") return oldRequest.promise;
      if (options.expiry === "2027-01-29") return newRequest.promise;
      return Promise.resolve([]);
    });

    render(root, {
      chain: null,
      symbol: "NIFTY",
      expiry: "2026-12-31",
      loadHistory: true,
      bufferSize: 25,
      onState: (next) => (state = next),
    });
    await flush();
    expect(loadSnapshots).toHaveBeenCalledWith("NIFTY", { limit: 25, expiry: "2026-12-31" });

    render(root, {
      chain: null,
      symbol: "NIFTY",
      expiry: "2027-01-29",
      loadHistory: true,
      bufferSize: 25,
      onState: (next) => (state = next),
    });
    await flush();
    expect(loadSnapshots).toHaveBeenCalledWith("NIFTY", { limit: 25, expiry: "2027-01-29" });

    // The new request returns a mixed batch (as if the backend filter failed):
    // only records matching the selected expiry and symbol may enter the buffer.
    await act(async () => {
      newRequest.resolve([
        makeHistoryRecord({ expiry: "2026-12-31", netGex: 999 }),
        makeHistoryRecord({ expiry: "2027-01-29", netGex: 222, capturedAt: "2027-01-29T09:15:00.000Z" }),
        makeHistoryRecord({ symbol: "BANKNIFTY", expiry: "2027-01-29", netGex: 333 }),
      ]);
      await Promise.resolve();
    });
    await flush();

    expect(state.buffer.getAll().map((s) => s.netGex)).toEqual([222]);

    // A late response for the previous expiry cannot repopulate the new buffer.
    await act(async () => {
      oldRequest.resolve([makeHistoryRecord({ expiry: "2026-12-31", netGex: 111 })]);
      await Promise.resolve();
    });
    await flush();

    expect(state.buffer.getAll().map((s) => s.netGex)).toEqual([222]);
  });

  it("does not fill the new expiry's buffer from a history request after switching back and forth", async () => {
    const requests = {
      "2026-12-31": deferred(),
      "2027-01-29": deferred(),
    };
    loadSnapshots.mockImplementation((symbol, options) => requests[options.expiry]?.promise ?? Promise.resolve([]));

    render(root, {
      chain: null,
      symbol: "NIFTY",
      expiry: "2026-12-31",
      loadHistory: true,
      onState: (next) => (state = next),
    });
    await flush();

    render(root, {
      chain: null,
      symbol: "NIFTY",
      expiry: "2027-01-29",
      loadHistory: true,
      onState: (next) => (state = next),
    });
    await flush();

    await act(async () => {
      requests["2026-12-31"].resolve([makeHistoryRecord({ expiry: "2026-12-31", netGex: 444 })]);
      await Promise.resolve();
    });
    await flush();
    expect(state.buffer.getAll()).toEqual([]);

    await act(async () => {
      requests["2027-01-29"].resolve([
        makeHistoryRecord({ expiry: "2027-01-29", netGex: 555, capturedAt: "2027-01-29T09:15:00.000Z" }),
      ]);
      await Promise.resolve();
    });
    await flush();
    expect(state.buffer.getAll().map((s) => s.netGex)).toEqual([555]);
  });

  it("keeps analytics unavailable when the history request fails", async () => {
    loadSnapshots.mockRejectedValueOnce(new Error("history unavailable"));
    render(root, {
      chain: null,
      symbol: "NIFTY",
      expiry: "2026-12-31",
      loadHistory: true,
      onState: (next) => (state = next),
    });
    await flush();

    expect(state.analytics).toBeNull();
    expect(state.buffer.getAll()).toEqual([]);
  });

  it("does not let a late history response replace or invalidate a live capture", async () => {
    const history = deferred();
    loadSnapshots.mockImplementationOnce(() => history.promise);
    render(root, {
      chain: makeChain(),
      symbol: "NIFTY",
      expiry: "2026-12-31",
      loadHistory: true,
      persistToBackend: false,
      onState: (next) => (state = next),
    });
    await flush();

    const liveNetGex = state.latestSnapshot?.netGex;
    expect(Number.isFinite(liveNetGex)).toBe(true);
    expect(state.buffer.size()).toBe(1);

    await act(async () => {
      history.resolve([
        makeHistoryRecord({ netGex: 111, capturedAt: "2026-12-31T09:15:00.000Z" }),
      ]);
      await Promise.resolve();
    });
    await flush();

    expect(state.latestSnapshot.netGex).toBe(liveNetGex);
    expect(state.buffer.size()).toBe(1);
    expect(state.buffer.getAll().map((snapshot) => snapshot.netGex)).toEqual([liveNetGex]);
  });
});
