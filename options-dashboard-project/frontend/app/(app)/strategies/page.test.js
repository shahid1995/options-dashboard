// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";
import { createMounter, stubMatchMedia } from "@/test/appTestUtils";

const h = vi.hoisted(() => {
  const state = {
    loggedIn: true,
    templates: [],
    reject: null,
    duplicateCalls: [],
    deleteCalls: [],
    renameCalls: [],
    renamePromise: null,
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
    return h.state.renamePromise || Promise.resolve({});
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

const { mount, flush, unmountAll } = createMounter(MyStrategiesPage);
function click(el) {
  act(() => {
    el.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia();
  h.state.loggedIn = true;
  h.state.templates = [];
  h.state.reject = null;
  h.state.duplicateCalls = [];
  h.state.deleteCalls = [];
  h.state.renameCalls = [];
  h.state.renamePromise = null;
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

  it("creates a unique name when duplicating a strategy more than once", async () => {
    h.state.templates = [
      { id: 7, name: "Collar", symbol: "NIFTY", legs: [] },
      { id: 8, name: "Collar (copy)", symbol: "NIFTY", legs: [] },
    ];
    const { container } = mount();
    await flush();
    const dupBtn = [...container.querySelectorAll("button")].find((b) => b.textContent === "Duplicate");
    click(dupBtn);
    await flush();
    expect(h.state.duplicateCalls).toEqual([[7, "Collar (copy 2)"]]);
  });

  it("requires an explicit in-page confirmation before deleting", async () => {
    h.state.templates = [{ id: 9, name: "Temp", symbol: "NIFTY", legs: [] }];
    window.confirm = vi.fn();
    const { container } = mount();
    await flush();
    const delBtn = [...container.querySelectorAll("button")].find((b) => b.textContent === "Delete");
    click(delBtn);
    await flush();
    expect(h.state.deleteCalls).toEqual([]);
    expect(container.textContent).toContain("Confirm delete");
    expect(window.confirm).not.toHaveBeenCalled();
    click([...container.querySelectorAll("button")].find((b) => b.textContent === "Confirm delete"));
    await flush();
    expect(h.state.deleteCalls).toEqual([9]);
  });

  it("renames a strategy through the inline editor without a browser prompt", async () => {
    h.state.templates = [{ id: 12, name: "Old name", symbol: "NIFTY", legs: [] }];
    window.prompt = vi.fn();
    const { container } = mount();
    await flush();
    click([...container.querySelectorAll("button")].find((b) => b.textContent === "Rename"));
    await flush();
    const input = container.querySelector('input[aria-label="Strategy name"]');
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
      setter.call(input, "New name");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();
    click([...container.querySelectorAll("button")].find((b) => b.textContent === "Save"));
    await flush();
    expect(window.prompt).not.toHaveBeenCalled();
    expect(h.state.renameCalls).toEqual([[12, { name: "New name", symbol: "NIFTY" }]]);
  });

  it("does not close another template's editor when a pending rename completes", async () => {
    h.state.templates = [
      { id: 21, name: "Template A", symbol: "NIFTY", legs: [] },
      { id: 22, name: "Template B", symbol: "BANKNIFTY", legs: [] },
    ];
    let resolveRename;
    h.state.renamePromise = new Promise((resolve) => { resolveRename = resolve; });

    const { container } = mount();
    await flush();
    const cards = [...container.querySelectorAll("article")];
    click([...cards[0].querySelectorAll("button")].find((button) => button.textContent === "Rename"));
    await flush();

    const firstEditor = cards[0].querySelector('input[aria-label="Strategy name"]');
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
      setter.call(firstEditor, "Template A renamed");
      firstEditor.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();
    click([...cards[0].querySelectorAll("button")].find((button) => button.textContent === "Save"));
    await flush();

    // A remains pending; open a different template's editor.
    click([...cards[1].querySelectorAll("button")].find((button) => button.textContent === "Rename"));
    await flush();
    expect(cards[1].querySelector('input[aria-label="Strategy name"]')).not.toBeNull();

    await act(async () => {
      resolveRename({});
      await h.state.renamePromise;
    });
    await flush();

    expect(cards[1].querySelector('input[aria-label="Strategy name"]')).not.toBeNull();
    expect(cards[1].querySelector('input[aria-label="Strategy name"]').value).toBe("Template B");
  });

  it("surfaces a load error with a retry rather than an empty list", async () => {
    h.state.reject = { message: "templates unavailable" };
    const { container } = mount();
    await flush();
    expect(container.textContent).toContain("templates unavailable");
    expect(container.textContent).toContain("Retry");
  });
});
