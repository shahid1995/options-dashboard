// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

const h = vi.hoisted(() => {
  const state = {
    loggedIn: true,
    templates: [],
    reject: null,
    duplicateCalls: [],
    deleteCalls: [],
    renameCalls: [],
  };
  return { state };
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/strategies",
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(() => Promise.resolve({ logged_in: h.state.loggedIn })),
  getStrategyTemplates: vi.fn(() =>
    h.state.reject ? Promise.reject(h.state.reject) : Promise.resolve(h.state.templates)
  ),
  updateStrategyTemplate: vi.fn((id, payload) => {
    h.state.renameCalls.push([id, payload]);
    return Promise.resolve({});
  }),
  duplicateStrategyTemplate: vi.fn((id, newName) => {
    h.state.duplicateCalls.push([id, newName]);
    return Promise.resolve({});
  }),
  deleteStrategyTemplate: vi.fn((id) => {
    h.state.deleteCalls.push(id);
    return Promise.resolve({});
  }),
  isAuthError: (e) => e?.response?.status === 401,
}));

vi.mock("@/lib/session", () => ({ captureSessionFromUrl: vi.fn() }));

import MyStrategiesPage from "./page";

const mounted = [];
function mount() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => root.render(React.createElement(MyStrategiesPage)));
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
function click(el) {
  act(() => {
    el.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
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
  h.state.templates = [];
  h.state.reject = null;
  h.state.duplicateCalls = [];
  h.state.deleteCalls = [];
  h.state.renameCalls = [];
});
afterEach(() => unmountAll());

describe("My Strategies (/strategies)", () => {
  it("shows the empty state with a build-your-first-strategy action", async () => {
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Build your first strategy");
    expect(container.querySelector('a[href="/paper"]')).not.toBeNull();
  });

  it("lists saved templates with their leg count and no invented performance stats", async () => {
    h.state.templates = [
      { id: 1, name: "Iron Condor", symbol: "NIFTY", legs: [{}, {}, {}, {}], created_at: "2026-12-20T10:00:00Z" },
    ];
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("Iron Condor");
    expect(container.textContent).toContain("4 legs");
    // No performance/win-rate metric is fabricated from template metadata.
    expect(container.textContent.toLowerCase()).not.toContain("win rate");
    expect(container.textContent.toLowerCase()).not.toContain("win-rate");
  });

  it("filters saved strategies by search query", async () => {
    h.state.templates = [
      { id: 1, name: "Collar", symbol: "NIFTY", legs: [] },
      { id: 2, name: "Straddle", symbol: "BANKNIFTY", legs: [] },
    ];
    const { container } = mount();
    await flush();
    const input = container.querySelector('input[type="search"]');
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
      setter.call(input, "straddle");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();
    expect(container.textContent).toContain("Straddle");
    expect(container.textContent).not.toContain("Collar");
  });

  it("duplicates a strategy through the existing template API", async () => {
    h.state.templates = [{ id: 7, name: "Collar", symbol: "NIFTY", legs: [] }];
    const { container } = mount();
    await flush();
    const dupBtn = [...container.querySelectorAll("button")].find((b) => b.textContent === "Duplicate");
    click(dupBtn);
    await flush();
    expect(h.state.duplicateCalls).toEqual([[7, "Collar (copy)"]]);
  });

  it("deletes a strategy only after confirmation", async () => {
    h.state.templates = [{ id: 9, name: "Temp", symbol: "NIFTY", legs: [] }];
    window.confirm = vi.fn(() => true);
    const { container } = mount();
    await flush();
    const delBtn = [...container.querySelectorAll("button")].find((b) => b.textContent === "Delete");
    click(delBtn);
    await flush();
    expect(window.confirm).toHaveBeenCalled();
    expect(h.state.deleteCalls).toEqual([9]);
  });

  it("surfaces a load error with a retry rather than an empty list", async () => {
    h.state.reject = { message: "templates unavailable" };
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("templates unavailable");
    expect(container.textContent).toContain("Retry");
  });
});
