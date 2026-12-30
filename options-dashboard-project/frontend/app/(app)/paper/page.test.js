// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act } from "react-dom/test-utils";
import { createMounter, click, stubMatchMedia } from "@/test/appTestUtils";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const navState = vi.hoisted(() => ({ template: null }));
const storageState = vi.hoisted(() => ({ drafts: [] }));

vi.mock("next/navigation", () => ({
  useSearchParams: () => ({
    get: (key) => (key === "template" ? navState.template : null),
  }),
}));

vi.mock("@/lib/session", () => ({
  captureSessionFromUrl: vi.fn(),
  getSessionId: () => null,
  clearSessionId: vi.fn(),
}));

vi.mock("@/components/MarketStatusProvider", () => ({
  useMarketStatus: () => ({
    marketStatus: { status: "open", session_state: "open" },
    refreshMarketStatus: async () => ({ status: "open" }),
  }),
}));

vi.mock("@/lib/storage", () => ({
  loadJSON: (key, fallback) =>
    key === "options_dashboard_drafts_v1" ? storageState.drafts : fallback,
  saveJSON: () => {},
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(),
  getExpiries: vi.fn(),
  getChain: vi.fn(),
  isAuthError: vi.fn(() => false),
  getPaperJournal: vi.fn(),
  getPaperPositions: vi.fn(),
  getPaperPortfolio: vi.fn(),
  getPaperAnalytics: vi.fn(),
  getPaperCapital: vi.fn(),
  getBrokerProfile: vi.fn(),
  submitPaperExecution: vi.fn(),
  exitPaperPosition: vi.fn(),
  exitPaperStrategy: vi.fn(),
  exitAllPaperPositions: vi.fn(),
  resetPaperPortfolio: vi.fn(),
  getStrategyTemplates: vi.fn(),
  createStrategyTemplate: vi.fn(),
  updateStrategyTemplate: vi.fn(),
  duplicateStrategyTemplate: vi.fn(),
  deleteStrategyTemplate: vi.fn(),
  resolveTemplateLegs: vi.fn(),
  executeTemplatePreview: vi.fn(),
  executeTemplate: vi.fn(),
}));

vi.mock("recharts", () => {
  const Comp = () => null;
  return {
    ComposedChart: Comp,
    Bar: Comp,
    Line: Comp,
    Area: Comp,
    LineChart: Comp,
    XAxis: Comp,
    YAxis: Comp,
    CartesianGrid: Comp,
    Tooltip: Comp,
    ReferenceLine: Comp,
    ResponsiveContainer: ({ children }) => children,
  };
});

import PaperTradingPage from "./page";
import * as api from "@/lib/api";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function chainResponse(spot, strike = 25000) {
  const leg = { ltp: 120, oi: 1000, volume: 10, iv: 12, delta: 0.5, gamma: 0.01, theta: -1, vega: 0.1 };
  return {
    underlying_spot_price: spot,
    chain: [{ strike, call: { ...leg }, put: { ...leg } }],
  };
}

function makeTemplate(overrides = {}) {
  const strike = overrides.strike ?? 61234;
  const expiry = overrides.expiry ?? "2025-01-30";
  const symbol = overrides.symbol ?? "NIFTY";
  return {
    id: overrides.id ?? 7,
    name: overrides.name ?? "Late Template",
    symbol,
    legs: [
      {
        id: 1,
        template_id: 7,
        position: 0,
        action: "buy",
        option_type: "call",
        strike,
        expiry,
        quantity: 1,
        lot_size: 65,
        price: 100,
      },
    ],
  };
}

function findButton(container, text) {
  return [...container.querySelectorAll("button")].find((b) => b.textContent.trim().includes(text));
}

function expirySelect(container) {
  return [...container.querySelectorAll("select")].find((s) =>
    [...s.options].some((o) => /^\d{4}-\d{2}-\d{2}$/.test(o.value))
  );
}

function strategyNameInput(container) {
  return container.querySelector('input[placeholder="Strategy name"]');
}

function makeDraft(overrides = {}) {
  const expiry = overrides.expiry ?? "2025-01-30";
  return {
    id: overrides.id ?? "draft-1",
    name: overrides.name ?? "My Draft",
    symbol: overrides.symbol ?? "NIFTY",
    expiry,
    legs: [
      {
        id: "draft-leg-1",
        type: "call",
        action: "buy",
        strike: overrides.strike ?? 33333,
        qty: 1,
        expiry,
        price: 100,
      },
    ],
    source: "custom",
    strategyId: "draft-strategy-1",
    createdAt: "2025-01-01T09:15:00.000Z",
  };
}

let mounted = [];

function mountPage() {
  const harness = createMounter(PaperTradingPage);
  mounted.push(harness);
  const { container } = harness.mount();
  return { harness, container };
}

async function flushTimes(harness, times = 4) {
  for (let i = 0; i < times; i += 1) await harness.flush();
}

beforeEach(() => {
  vi.clearAllMocks();
  mounted = [];
  navState.template = null;
  storageState.drafts = [];
  stubMatchMedia(false);

  api.isAuthError.mockReturnValue(false);
  api.getStatus.mockResolvedValue({ logged_in: true });
  api.getExpiries.mockResolvedValue({ expiries: ["2025-01-30"] });
  api.getChain.mockResolvedValue(chainResponse(12345));
  api.getPaperJournal.mockResolvedValue({ trades: [] });
  api.getPaperPositions.mockResolvedValue([]);
  api.getPaperPortfolio.mockResolvedValue({});
  api.getPaperAnalytics.mockResolvedValue({});
  api.getPaperCapital.mockResolvedValue({});
  api.getBrokerProfile.mockResolvedValue({});
  api.getStrategyTemplates.mockResolvedValue([]);
  api.resolveTemplateLegs.mockResolvedValue({ legs: [] });
});

afterEach(() => {
  mounted.forEach(({ unmountAll }) => unmountAll());
});

describe("Paper page — expiry and chain response races", () => {
  it("ignores a stale expiry success that resolves after a symbol switch", async () => {
    navState.template = "7";
    const niftyExpiries = deferred();
    const bankExpiries = deferred();
    const bankTemplate = makeTemplate({ name: "Bank Template", symbol: "BANKNIFTY", expiry: "2025-02-27", strike: 51234 });
    api.getStrategyTemplates.mockResolvedValue([bankTemplate]);
    api.getExpiries.mockImplementation((symbol) =>
      symbol === "NIFTY" ? niftyExpiries.promise : bankExpiries.promise
    );
    api.getChain.mockResolvedValue(chainResponse(20000));

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);
    expect(api.getExpiries).toHaveBeenCalledWith("NIFTY");
    expect(api.getExpiries).toHaveBeenCalledWith("BANKNIFTY");

    bankExpiries.resolve({ expiries: ["2025-02-27"] });
    await flushTimes(harness, 4);
    expect(expirySelect(container).value).toBe("2025-02-27");

    niftyExpiries.resolve({ expiries: ["2025-01-30"] });
    await flushTimes(harness, 4);

    expect(expirySelect(container).value).toBe("2025-02-27");
    expect(api.getChain).not.toHaveBeenCalledWith("NIFTY", "2025-01-30");
  });

  it("ignores a stale expiry failure that rejects after a symbol switch", async () => {
    navState.template = "7";
    const niftyExpiries = deferred();
    const bankExpiries = deferred();
    const bankTemplate = makeTemplate({ name: "Bank Template", symbol: "BANKNIFTY", expiry: "2025-02-27", strike: 51234 });
    api.getStrategyTemplates.mockResolvedValue([bankTemplate]);
    api.getExpiries.mockImplementation((symbol) =>
      symbol === "NIFTY" ? niftyExpiries.promise : bankExpiries.promise
    );
    api.getChain.mockResolvedValue(chainResponse(20000));

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);

    bankExpiries.resolve({ expiries: ["2025-02-27"] });
    await flushTimes(harness, 4);
    expect(expirySelect(container).value).toBe("2025-02-27");

    niftyExpiries.reject(new Error("stale expiry failure"));
    await flushTimes(harness, 4);

    expect(expirySelect(container).value).toBe("2025-02-27");
    expect(container.textContent).not.toContain("stale expiry failure");
  });

  it("ignores a stale chain success that resolves after a symbol switch", async () => {
    navState.template = "7";
    const niftyChain = deferred();
    const templates = deferred();
    const bankTemplate = makeTemplate({ name: "Bank Template", symbol: "BANKNIFTY", expiry: "2025-01-30", strike: 51234 });
    api.getStrategyTemplates.mockImplementationOnce(() => templates.promise).mockResolvedValue([]);
    api.getExpiries.mockResolvedValue({ expiries: ["2025-01-30"] });
    api.getChain.mockImplementation((symbol) =>
      symbol === "NIFTY" ? niftyChain.promise : Promise.resolve(chainResponse(20000))
    );

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);
    expect(api.getChain).toHaveBeenCalledWith("NIFTY", "2025-01-30");

    templates.resolve([bankTemplate]);
    await flushTimes(harness, 8);
    expect(container.textContent).toContain("20,000.00");

    niftyChain.resolve(chainResponse(111.11));
    await flushTimes(harness, 4);

    expect(container.textContent).toContain("20,000.00");
    expect(container.textContent).not.toContain("111.11");
  });

  it("ignores a stale chain failure that rejects after a symbol switch", async () => {
    navState.template = "7";
    const niftyChain = deferred();
    const templates = deferred();
    const bankTemplate = makeTemplate({ name: "Bank Template", symbol: "BANKNIFTY", expiry: "2025-01-30", strike: 51234 });
    api.getStrategyTemplates.mockImplementationOnce(() => templates.promise).mockResolvedValue([]);
    api.getExpiries.mockResolvedValue({ expiries: ["2025-01-30"] });
    api.getChain.mockImplementation((symbol) =>
      symbol === "NIFTY" ? niftyChain.promise : Promise.resolve(chainResponse(20000))
    );

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);

    templates.resolve([bankTemplate]);
    await flushTimes(harness, 8);
    expect(container.textContent).toContain("20,000.00");

    niftyChain.reject(new Error("stale chain failure"));
    await flushTimes(harness, 4);

    expect(container.textContent).toContain("20,000.00");
    expect(container.textContent).not.toContain("stale chain failure");
  });
});

describe("Paper page — expiry failure recovery", () => {
  it("shows the expiry error and Retry, then recovers the expiries and chain on retry", async () => {
    api.getExpiries
      .mockRejectedValueOnce(new Error("expiry fetch failed"))
      .mockResolvedValueOnce({ expiries: ["2025-01-30"] });

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);

    expect(container.textContent).toContain("expiry fetch failed");
    const retry = findButton(container, "Retry");
    expect(retry).toBeTruthy();

    click(retry);
    await flushTimes(harness, 6);

    expect(api.getExpiries).toHaveBeenCalledTimes(2);
    expect(container.textContent).not.toContain("expiry fetch failed");
    expect(expirySelect(container).value).toBe("2025-01-30");
    expect(api.getChain).toHaveBeenCalledWith("NIFTY", "2025-01-30");
    expect(container.textContent).toContain("12,345.00");
  });

  it("recovers a cross-symbol URL template after its expiry fetch fails", async () => {
    navState.template = "7";
    const bankTemplate = makeTemplate({ name: "Bank Late Template", symbol: "BANKNIFTY", expiry: "2025-02-27", strike: 51234 });
    api.getStrategyTemplates.mockResolvedValue([bankTemplate]);
    let bankCalls = 0;
    api.getExpiries.mockImplementation((symbol) => {
      if (symbol === "BANKNIFTY") {
        bankCalls += 1;
        return bankCalls === 1
          ? Promise.reject(new Error("bank expiries down"))
          : Promise.resolve({ expiries: ["2025-02-27"] });
      }
      return new Promise(() => {});
    });
    api.getChain.mockResolvedValue(chainResponse(46000));

    const { harness, container } = mountPage();
    await flushTimes(harness, 8);

    expect(api.getExpiries).toHaveBeenCalledWith("BANKNIFTY");
    expect(container.textContent).toContain("bank expiries down");
    const retry = findButton(container, "Retry");
    expect(retry).toBeTruthy();

    click(retry);
    await flushTimes(harness, 8);

    expect(container.textContent).not.toContain("bank expiries down");
    expect(expirySelect(container).value).toBe("2025-02-27");
    expect(api.getChain).toHaveBeenCalledWith("BANKNIFTY", "2025-02-27");
    expect(container.textContent).toContain("51,234");
  });

  it("keeps an expiry failure visible after a template leg chain succeeds", async () => {
    navState.template = "7";
    const bankExpiries = deferred();
    const bankChain = deferred();
    api.getStrategyTemplates.mockResolvedValue([
      makeTemplate({ symbol: "BANKNIFTY", expiry: "2025-02-27", strike: 51234 }),
    ]);
    api.getExpiries.mockImplementation((symbol) =>
      symbol === "BANKNIFTY"
        ? bankExpiries.promise
        : Promise.resolve({ expiries: ["2025-01-30"] })
    );
    api.getChain.mockImplementation((symbol) =>
      symbol === "BANKNIFTY" ? bankChain.promise : Promise.resolve(chainResponse(12345))
    );

    const { harness, container } = mountPage();
    await flushTimes(harness, 8);

    bankExpiries.reject(new Error("bank expiries down"));
    await flushTimes(harness, 4);
    expect(container.textContent).toContain("bank expiries down");

    bankChain.resolve(chainResponse(46000));
    await flushTimes(harness, 4);

    expect(container.textContent).toContain("bank expiries down");
    expect(findButton(container, "Retry")).toBeTruthy();
    expect(container.textContent).not.toContain("Loading chain…");
  });

  it("does not stay on Loading chain when the expiry list is empty", async () => {
    api.getExpiries.mockResolvedValue({ expiries: [] });

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);

    expect(container.textContent).toContain("No expiries available for NIFTY.");
    expect(findButton(container, "Retry")).toBeTruthy();
    expect(container.textContent).not.toContain("Loading chain…");
    expect(api.getChain).not.toHaveBeenCalled();
  });
});

describe("Paper page — dirty-state protection", () => {
  it("applies a URL template when the builder is clean (control)", async () => {
    navState.template = "7";
    api.getStrategyTemplates.mockResolvedValue([makeTemplate()]);

    const { harness, container } = mountPage();
    await flushTimes(harness, 8);

    expect(api.getStrategyTemplates).toHaveBeenCalled();
    expect(container.textContent).toContain("61,234");
  });

  it("Reset Prices marks the builder dirty and blocks a late URL template", async () => {
    navState.template = "7";
    const templates = deferred();
    api.getStrategyTemplates.mockImplementationOnce(() => templates.promise).mockResolvedValue([]);

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);

    const resetPrices = findButton(container, "Reset Prices");
    expect(resetPrices).toBeTruthy();
    click(resetPrices);

    templates.resolve([makeTemplate()]);
    await flushTimes(harness, 8);

    expect(api.getStrategyTemplates).toHaveBeenCalledTimes(1);
    expect(container.textContent).not.toContain("61,234");
  });

  it("Clear Trades marks the builder dirty and blocks a late URL template", async () => {
    navState.template = "7";
    const templates = deferred();
    api.getStrategyTemplates.mockImplementationOnce(() => templates.promise).mockResolvedValue([]);

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);

    const clearTrades = findButton(container, "Clear Trades");
    expect(clearTrades).toBeTruthy();
    click(clearTrades);

    templates.resolve([makeTemplate()]);
    await flushTimes(harness, 8);

    expect(api.getStrategyTemplates).toHaveBeenCalledTimes(1);
    expect(container.textContent).not.toContain("61,234");
  });

  it("keeps a manually selected ready-made strategy when the template list resolves late", async () => {
    navState.template = "7";
    const templates = deferred();
    api.getStrategyTemplates.mockImplementationOnce(() => templates.promise).mockResolvedValue([]);

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);

    click(findButton(container, "Buy Call"));
    await harness.flush();
    expect(strategyNameInput(container).value).toBe("Buy Call");

    templates.resolve([makeTemplate()]);
    await flushTimes(harness, 8);

    expect(strategyNameInput(container).value).toBe("Buy Call");
    expect(container.textContent).toContain("25,000");
    expect(container.textContent).not.toContain("61,234");
    expect(container.textContent).not.toContain("Late Template");
  });

  it("keeps a manually loaded draft when the template list resolves late", async () => {
    navState.template = "7";
    storageState.drafts = [makeDraft()];
    const templates = deferred();
    api.getStrategyTemplates.mockImplementationOnce(() => templates.promise).mockResolvedValue([]);

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);
    click(findButton(container, "Draft Portfolios"));
    await harness.flush();
    click(findButton(container, "Load"));
    await harness.flush();
    expect(strategyNameInput(container).value).toBe("My Draft");

    templates.resolve([makeTemplate()]);
    await flushTimes(harness, 8);

    expect(strategyNameInput(container).value).toBe("My Draft");
    expect(container.textContent).toContain("33,333");
    expect(container.textContent).not.toContain("61,234");
  });
});

describe("Paper page — deferred draft intent", () => {
  it("keeps a cross-symbol draft after its deferred callback and blocks the URL template", async () => {
    navState.template = "7";
    storageState.drafts = [
      makeDraft({ symbol: "BANKNIFTY", expiry: "2025-02-27", strike: 33333 }),
    ];
    const templates = deferred();
    api.getStrategyTemplates.mockImplementationOnce(() => templates.promise).mockResolvedValue([]);
    api.getExpiries.mockImplementation((symbol) =>
      Promise.resolve({ expiries: symbol === "BANKNIFTY" ? ["2025-02-27"] : ["2025-01-30"] })
    );
    api.getChain.mockResolvedValue(chainResponse(20000));

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);
    click(findButton(container, "Draft Portfolios"));
    await harness.flush();
    click(findButton(container, "Load"));
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await flushTimes(harness, 4);

    expect(strategyNameInput(container).value).toBe("My Draft");
    expect(container.textContent).toContain("33,333");

    templates.resolve([makeTemplate()]);
    await flushTimes(harness, 8);

    expect(strategyNameInput(container).value).toBe("My Draft");
    expect(container.textContent).toContain("33,333");
    expect(container.textContent).not.toContain("61,234");
  });

  it("still loads an explicitly selected saved template after a manual selection", async () => {
    navState.template = "7";
    const templates = deferred();
    api.getStrategyTemplates.mockImplementationOnce(() => templates.promise);

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);
    click(findButton(container, "Buy Call"));
    await harness.flush();

    templates.resolve([
      makeTemplate(),
      makeTemplate({ id: 8, name: "Other Saved", strike: 44444 }),
    ]);
    await flushTimes(harness, 8);

    click(findButton(container, "My Strategies"));
    await harness.flush();
    const loadButtons = [...container.querySelectorAll("button")].filter(
      (button) => button.textContent.trim() === "Load"
    );
    expect(loadButtons.length).toBe(2);
    click(loadButtons[1]);
    await flushTimes(harness, 4);

    expect(strategyNameInput(container).value).toBe("Other Saved");
    expect(container.textContent).toContain("44,444");
  });
});

describe("Paper page — template and expiry precedence", () => {
  it("keeps a same-symbol template expiry that is not the first listed expiry", async () => {
    navState.template = "7";
    api.getExpiries.mockResolvedValue({ expiries: ["2025-01-30", "2025-02-27"] });
    api.getStrategyTemplates.mockResolvedValue([makeTemplate({ expiry: "2025-02-27" })]);
    api.getChain.mockResolvedValue(chainResponse(12345));

    const { harness, container } = mountPage();
    await flushTimes(harness, 8);

    expect(expirySelect(container).value).toBe("2025-02-27");
    expect(container.textContent).toContain("61,234");
    expect(api.getChain).toHaveBeenCalledWith("NIFTY", "2025-02-27");
  });

  it("does not let a late expiry-list response override a template that applied while it was loading", async () => {
    navState.template = "7";
    const expiries = deferred();
    api.getExpiries.mockImplementation(() => expiries.promise);
    api.getStrategyTemplates.mockResolvedValue([makeTemplate({ expiry: "2025-02-27" })]);
    api.getChain.mockResolvedValue(chainResponse(12345));

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);

    expiries.resolve({ expiries: ["2025-01-30", "2025-02-27"] });
    await flushTimes(harness, 6);

    expect(expirySelect(container).value).toBe("2025-02-27");
    expect(container.textContent).toContain("61,234");
  });

  it("applies a template with its exact expiry after the expiry list resolves first", async () => {
    navState.template = "7";
    const templates = deferred();
    api.getExpiries.mockResolvedValue({ expiries: ["2025-01-30", "2025-02-27"] });
    api.getStrategyTemplates.mockImplementationOnce(() => templates.promise).mockResolvedValue([]);
    api.getChain.mockResolvedValue(chainResponse(12345));

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);
    expect(expirySelect(container).value).toBe("2025-01-30");

    templates.resolve([makeTemplate({ expiry: "2025-02-27" })]);
    await flushTimes(harness, 8);

    expect(expirySelect(container).value).toBe("2025-02-27");
    expect(container.textContent).toContain("61,234");
    expect(api.getChain).toHaveBeenCalledWith("NIFTY", "2025-02-27");
  });

  it("shows an available expiry for a cross-symbol template with an unavailable saved expiry while preserving its legs", async () => {
    navState.template = "7";
    api.getStrategyTemplates.mockResolvedValue([
      makeTemplate({ symbol: "BANKNIFTY", expiry: "2025-03-27", strike: 51234 }),
    ]);
    api.getExpiries.mockImplementation((symbol) =>
      Promise.resolve({
        expiries: symbol === "BANKNIFTY" ? ["2025-02-27", "2025-04-24"] : ["2025-01-30"],
      })
    );
    api.getChain.mockResolvedValue(chainResponse(46000));

    const { harness, container } = mountPage();
    await flushTimes(harness, 10);

    // The builder reaches an available expiry, while the template leg keeps
    // its saved expiry so execution validation blocks the incompatible leg.
    expect(expirySelect(container).value).toBe("2025-02-27");
    expect(container.textContent).toContain("51,234");
    expect(api.getChain).toHaveBeenCalledWith("BANKNIFTY", "2025-03-27");
    expect(container.textContent).not.toContain("Loading chain…");
  });

  it("recovers a URL template after the template list fails and is retried", async () => {
    navState.template = "7";
    let calls = 0;
    api.getStrategyTemplates.mockImplementation(() => {
      calls += 1;
      return calls === 1
        ? Promise.reject(new Error("templates service down"))
        : Promise.resolve([makeTemplate({ expiry: "2025-02-27" })]);
    });
    api.getExpiries.mockResolvedValue({ expiries: ["2025-01-30", "2025-02-27"] });
    api.getChain.mockResolvedValue(chainResponse(12345));

    const { harness, container } = mountPage();
    await flushTimes(harness, 8);
    expect(container.textContent).not.toContain("61,234");

    click(findButton(container, "My Strategies"));
    await flushTimes(harness, 2);
    expect(container.textContent).toContain("templates service down");

    const retry = findButton(container, "Retry");
    expect(retry).toBeTruthy();
    click(retry);
    await flushTimes(harness, 8);

    expect(api.getStrategyTemplates).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("61,234");
    expect(expirySelect(container).value).toBe("2025-02-27");
  });

  it("does not apply an unknown template id after a genuinely successful list load", async () => {
    navState.template = "999";
    api.getExpiries.mockResolvedValue({ expiries: ["2025-01-30"] });
    api.getStrategyTemplates.mockResolvedValue([]);

    const { harness, container } = mountPage();
    await flushTimes(harness, 8);

    expect(api.getStrategyTemplates).toHaveBeenCalledTimes(1);
    expect(container.textContent).not.toContain("61,234");
    expect(container.textContent).not.toContain("templates service down");
    expect(expirySelect(container).value).toBe("2025-01-30");
  });

  it("ignores a late template list response after the user switches symbol", async () => {
    navState.template = "7";
    const templates = deferred();
    api.getStrategyTemplates.mockImplementationOnce(() => templates.promise).mockResolvedValue([]);
    api.getExpiries.mockImplementation((symbol) =>
      Promise.resolve({ expiries: symbol === "BANKNIFTY" ? ["2025-02-27"] : ["2025-01-30"] })
    );
    api.getChain.mockResolvedValue(chainResponse(20000));

    const { harness, container } = mountPage();
    await flushTimes(harness, 6);
    click(findButton(container, "BANKNIFTY"));
    await flushTimes(harness, 6);
    expect(expirySelect(container).value).toBe("2025-02-27");

    templates.resolve([makeTemplate({ name: "Late NIFTY Template", expiry: "2025-01-30", strike: 61234 })]);
    await flushTimes(harness, 8);

    expect(expirySelect(container).value).toBe("2025-02-27");
    expect(container.textContent).not.toContain("61,234");
  });
});
