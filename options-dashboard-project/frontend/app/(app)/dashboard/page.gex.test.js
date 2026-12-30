// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { act } from "react-dom/test-utils";
import { createMounter, stubMatchMedia } from "@/test/appTestUtils";

const h = vi.hoisted(() => ({
  chain: null,
  loadSnapshots: vi.fn(),
  saveSnapshot: vi.fn(() => Promise.resolve({ ok: true })),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/dashboard",
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(() => Promise.resolve({ logged_in: true })),
  getMe: vi.fn(() => Promise.resolve({ email: "trader@example.com", display_name: "Trader" })),
  getExpiries: vi.fn(() => Promise.resolve({ expiries: ["2026-12-31"] })),
  getPaperCapital: vi.fn(() =>
    Promise.resolve({
      paper_available_cash: { value: 100000, source: "CALCULATED", status: "available" },
      capital_used: { value: 12500, source: "CALCULATED", status: "available" },
      paper_starting_capital: { value: 500000, source: "CALCULATED", status: "available" },
      status: "available",
    })
  ),
  getPaperOrdersFiltered: vi.fn(() => Promise.resolve({ orders: [] })),
  getAnalyticsTokenStatus: vi.fn(() => Promise.resolve({ has_analytics_token: true })),
  getBrokerProfile: vi.fn(() => Promise.resolve({ profile: { name: "Trader" } })),
  getGexRegime: vi.fn(() => Promise.resolve({ regimes: [] })),
  isAuthError: () => false,
}));

vi.mock("@/lib/session", () => ({ captureSessionFromUrl: vi.fn() }));

vi.mock("@/components/MarketStatusProvider", () => ({
  useMarketStatus: () => ({ status: "open", marketStatus: { message: "open" } }),
}));

vi.mock("@/lib/useChainFeed", () => ({
  useChainFeed: () => ({
    chain: h.chain,
    lastUpdated: h.chain ? new Date() : null,
    error: null,
    mode: "polling",
    sessionExpired: false,
  }),
}));

vi.mock("@/lib/gexPersistence", () => ({
  loadSnapshots: (...args) => h.loadSnapshots(...args),
  saveSnapshot: (...args) => h.saveSnapshot(...args),
}));

import HomeCommandCentre from "./page";

function makeChain() {
  return {
    symbol: "NIFTY",
    expiry_date: "2026-12-31",
    underlying_spot_price: 25123.45,
    chain: [
      {
        strike: 25000,
        call: { oi: 1000, iv: 14, gamma: 0.01, ltp: 100 },
        put: { oi: 500, iv: 16, gamma: 0.02, ltp: 90 },
      },
    ],
  };
}

describe("Dashboard live GEX with persisted history available", () => {
  const { mount, flush, unmountAll } = createMounter(HomeCommandCentre);

  beforeEach(() => {
    h.chain = null;
    h.loadSnapshots.mockReset();
    h.loadSnapshots.mockResolvedValue([
      {
        symbol: "NIFTY",
        expiry: "2026-12-31",
        capturedAt: new Date().toISOString(),
        netGex: 999999,
        spot: 25123.45,
        strikeData: [],
      },
    ]);
    stubMatchMedia();
  });

  afterEach(() => unmountAll());

  it("captures the first healthy live chain instead of waiting on saved history", async () => {
    const { container, root } = mount();
    await flush();
    await flush();

    // The dashboard hook must not fetch persisted snapshots at all.
    expect(h.loadSnapshots).not.toHaveBeenCalled();

    h.chain = makeChain();
    await act(async () => {
      root.render(<HomeCommandCentre />);
      await Promise.resolve();
    });
    await flush();
    await flush();

    expect(container.textContent).toContain("Live chain Net GEX");
    expect(container.textContent).toContain("Calculated from the current option-chain payload");
    expect(container.textContent).not.toContain("Live chain GEX unavailable");
  });
});
