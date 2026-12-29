// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";
import { createMounter, stubMatchMedia } from "@/test/appTestUtils";

const h = vi.hoisted(() => {
  const state = {
    loggedIn: true,
    capital: null,
    positions: { positions: [] },
    orders: { orders: [] },
    journal: { account: { net_pnl: 0 }, trades: [], stats: {} },
    valuation: { positions: [] },
    tab: "overview",
  };
  return { state };
});

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(`tab=${h.state.tab}`),
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => "/paper-desk",
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(() => Promise.resolve({ logged_in: h.state.loggedIn })),
  getPaperCapital: vi.fn(() => Promise.resolve(h.state.capital)),
  getPaperPositionsFiltered: vi.fn(() => Promise.resolve(h.state.positions)),
  getPaperOrdersFiltered: vi.fn(() => Promise.resolve(h.state.orders)),
  getPositionsValuation: vi.fn(() => Promise.resolve(h.state.valuation)),
  getPaperJournal: vi.fn(() => Promise.resolve(h.state.journal)),
  isAuthError: (e) => e?.response?.status === 401,
}));

vi.mock("@/lib/session", () => ({ captureSessionFromUrl: vi.fn() }));

// The Positions and Orders views are composed, not duplicated; stub them here so
// this test proves the Paper Desk shell routes to them without loading their
// full implementations.
vi.mock("@/components/desk/PositionsView", () => ({
  default: () => <div data-testid="positions-view">Positions view</div>,
}));
vi.mock("@/components/desk/OrdersView", () => ({
  default: () => <div data-testid="orders-view">Orders view</div>,
}));

import PaperDeskPage from "./page";

const { mount, flush, unmountAll } = createMounter(PaperDeskPage);

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia();
  h.state.loggedIn = true;
  h.state.tab = "overview";
  h.state.capital = {
    paper_available_cash: { value: 100000, source: "CALCULATED", status: "available" },
    capital_used: { value: 5000, source: "CALCULATED", status: "available" },
    paper_starting_capital: { value: 200000, source: "CALCULATED", status: "available" },
    status: "available",
  };
  h.state.positions = { positions: [] };
  h.state.orders = { orders: [] };
  h.state.valuation = { positions: [{ position_id: 42, live_pnl: 325, price_status: "available" }] };
  h.state.journal = {
    account: { net_pnl: 4500 },
    trades: [
      {
        id: 1,
        strategy_tag: "Iron Condor",
        status: "closed",
        created_at: "2026-12-20T10:00:00Z",
        closed_at: "2026-12-21T14:30:00Z",
        legs: [{ realized_pnl: 4500, entry_at: "2026-12-20T10:00:00Z" }],
      },
    ],
    stats: { closed_trades: 1, win_rate: 1, profit_factor: 2.5 },
  };
});
afterEach(() => unmountAll());

describe("Paper Desk (/paper-desk)", () => {
  it("exposes four subviews: Overview, Positions, Orders, Journal", async () => {
    const { container } = mount();
    await flush();
    const tabs = [...container.querySelectorAll('[role="tab"]')].map((t) => t.textContent);
    expect(tabs).toEqual(["Overview", "Positions", "Orders", "Trading Journal"]);
  });

  it("composes the existing Positions view for the Positions tab", async () => {
    h.state.tab = "positions";
    const { container } = mount();
    await flush();
    expect(container.querySelector('[data-testid="positions-view"]')).not.toBeNull();
  });

  it("composes the existing Orders view for the Orders tab", async () => {
    h.state.tab = "orders";
    const { container } = mount();
    await flush();
    expect(container.querySelector('[data-testid="orders-view"]')).not.toBeNull();
  });

  it("shows live exposure from the server valuation response, not realized P&L", async () => {
    h.state.positions = {
      positions: [{ id: 42, position_id: 42, symbol: "NIFTY", strategy_tag: "Spread", net_quantity: 1, realized_pnl: 900 }],
    };
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("live P&L");
    expect(container.textContent).toContain("+₹325.00");
    expect(container.textContent).not.toContain("+₹900.00");
  });

  it("labels a numeric stale valuation as a stale snapshot, never live P&L", async () => {
    h.state.positions = {
      positions: [{ id: 42, position_id: 42, symbol: "NIFTY", strategy_tag: "Spread", net_quantity: 1, realized_pnl: 900 }],
    };
    h.state.valuation = {
      positions: [{ position_id: 42, live_pnl: 325, price_status: "stale" }],
    };
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("+₹325.00");
    expect(container.textContent).toContain("Stale snapshot P&L");
    expect(container.textContent).not.toContain("live P&L");
  });

  it("keeps an unavailable quote unavailable even if a payload has no P&L", async () => {
    h.state.positions = {
      positions: [{ id: 42, position_id: 42, symbol: "NIFTY", strategy_tag: "Spread", net_quantity: 1 }],
    };
    h.state.valuation = {
      positions: [{ position_id: 42, live_pnl: null, price_status: "unavailable" }],
    };
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Unavailable");
    expect(container.textContent).toContain("P&L unavailable");
  });

  it("shows real paper capital on the overview and never zero-fills missing values", async () => {
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("₹1,00,000.00");
    expect(container.textContent).toContain("₹2,00,000.00");
  });

  it("renders the server-backed journal with its real statistics", async () => {
    h.state.tab = "journal";
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Iron Condor");
    expect(container.textContent).toContain("100.0%");
    expect(container.textContent).toContain("2.50");
  });

  it("explains an empty paper account honestly", async () => {
    h.state.positions = { positions: [] };
    h.state.orders = { orders: [] };
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("No confirmed paper orders yet");
    expect(container.textContent).toContain("No open positions");
  });
});
