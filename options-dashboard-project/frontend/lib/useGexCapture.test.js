// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

vi.mock("@/lib/gexPersistence", () => ({
  loadSnapshots: vi.fn(() => Promise.resolve([])),
  saveSnapshot: vi.fn(() => Promise.resolve()),
}));

import { useGexCapture } from "@/lib/useGexCapture";
import { loadSnapshots } from "@/lib/gexPersistence";

function makeChain(expiry) {
  return {
    symbol: "NIFTY",
    expiry_date: expiry,
    underlying_spot_price: 25123.45,
    chain: [
      {
        strike: 25000,
        call: { oi: 1000, iv: 14, gamma: 0.01 },
        put: { oi: 500, iv: 16, gamma: 0.02 },
      },
    ],
  };
}

function Harness({ chain, symbol, expiry, onState }) {
  const { latestSnapshot, analytics } = useGexCapture(chain, {
    symbol,
    expiry,
    loadHistory: false,
    persistToBackend: false,
    captureIntervalMs: 0,
    enableSweep: false,
  });
  // Expose latest state to the test via callback (render-time is fine for assertions via container)
  if (onState) onState({ latestSnapshot, analytics });
  return null;
}

describe("useGexCapture expiry invalidation", () => {
  let container;
  let root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.appendChild(container);
    vi.clearAllMocks();
  });

  afterEach(() => {
    if (root) {
      act(() => root.unmount());
      root = null;
    }
    container.remove();
  });

  it("invalidates capture when expiry changes", async () => {
    let state = null;
    const chainX = makeChain("2026-12-31");
    root = createRoot(container);
    act(() => {
      root.render(<Harness chain={chainX} symbol="NIFTY" expiry="2026-12-31" onState={(s) => (state = s)} />);
    });
    // allow effects
    await act(async () => {});
    expect(state.latestSnapshot).not.toBeNull();
    expect(state.latestSnapshot.expiry).toBe("2026-12-31");

    act(() => {
      root.render(<Harness chain={null} symbol="NIFTY" expiry="2027-01-29" onState={(s) => (state = s)} />);
    });
    await act(async () => {});
    expect(state.latestSnapshot).toBeNull();
  });

  it("ignores delayed history response from previous expiry", async () => {
    let resolveOld;
    const oldPromise = new Promise((r) => (resolveOld = r));
    loadSnapshots.mockImplementationOnce(() => oldPromise);

    let state = null;
    root = createRoot(container);
    act(() => {
      root.render(
        <Harness
          chain={null}
          symbol="NIFTY"
          expiry="2026-12-31"
          onState={(s) => (state = s)}
        />
      );
    });
    // render with loadHistory enabled by re-rendering? loadHistory is false in Harness. Need separate.
    // This test uses a custom harness with loadHistory true.
    root.unmount();
    root = null;
    container.remove();
    container = document.createElement("div");
    document.body.appendChild(container);

    // Redo with loadHistory true by using inline component
    function HistHarness({ expiry, onState }) {
      const { latestSnapshot, analytics } = useGexCapture(null, {
        symbol: "NIFTY",
        expiry,
        loadHistory: true,
        persistToBackend: false,
        captureIntervalMs: 0,
      });
      if (onState) onState({ latestSnapshot, analytics });
      return null;
    }

    root = createRoot(container);
    act(() => {
      root.render(<HistHarness expiry="2026-12-31" onState={(s) => (state = s)} />);
    });
    await act(async () => {});

    // switch expiry before old resolves
    act(() => {
      root.render(<HistHarness expiry="2027-01-29" onState={(s) => (state = s)} />);
    });
    await act(async () => {});

    // now resolve old response
    await act(async () => {
      resolveOld([{ capturedAt: new Date().toISOString(), netGex: 999, strikeData: [] }]);
      await Promise.resolve();
    });

    // analytics should not reflect old (999) — since new expiry has no history, analytics null
    expect(state.analytics).toBeNull();
  });

  it("invalidates when symbol and expiry change together", async () => {
    let state = null;
    const chainX = makeChain("2026-12-31");
    root = createRoot(container);
    act(() => {
      root.render(<Harness chain={chainX} symbol="NIFTY" expiry="2026-12-31" onState={(s) => (state = s)} />);
    });
    await act(async () => {});
    expect(state.latestSnapshot).not.toBeNull();

    act(() => {
      root.render(<Harness chain={null} symbol="BANKNIFTY" expiry="2027-01-29" onState={(s) => (state = s)} />);
    });
    await act(async () => {});
    expect(state.latestSnapshot).toBeNull();
  });

  it("keeps only the latest expiry after rapid chain switches", async () => {
    let state = null;
    root = createRoot(container);
    for (const exp of ["2026-12-31", "2027-01-29", "2027-02-26"]) {
      const chain = makeChain(exp);
      act(() => {
        root.render(<Harness chain={chain} symbol="NIFTY" expiry={exp} onState={(s) => (state = s)} />);
      });
      await act(async () => {});
    }
    expect(state.latestSnapshot).not.toBeNull();
    expect(state.latestSnapshot.expiry).toBe("2027-02-26");
  });
});
