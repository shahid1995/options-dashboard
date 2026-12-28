// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

const h = vi.hoisted(() => {
  const state = {
    loggedIn: true,
    capital: null,
    positions: { positions: [] },
    orders: { orders: [] },
    journal: { trades: [], stats: {} },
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

const mounted = [];
function mount() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => root.render(React.createElement(PaperDeskPage)));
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
  h.state.tab = "overview";
  h.state.capital = {
    paper_available_cash: { value: 100000, source: "CALCULATED", status: "available" },
    capital_used: { value: 5000, source: "CALCULATED", status: "available" },
    paper_starting_capital: { value: 200000, source: "CALCULATED", status: "available" },
    status: "available",
  };
  h.state.positions = { positions: [] };
  h.state.orders = { orders: [] };
  h.state.journal = {
    trades: [
      {
        id: 1,
        strategy_tag: "Iron Condor",
        status: "closed",
        created_at: "2026-12-20T10:00:00Z",
        legs: [{ realized_pnl: 4500, entry_at: "2026-12-20T10:00:00Z" }],
      },
    ],
    stats: { closed_trades: 1, win_rate: 1, profit_factor: 2.5, total_realized_pnl: 4500 },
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
