import { describe, it, expect, vi } from "vitest";
import {
  buildExecutionRequest,
  buildExitRequest,
  canTrade,
  filterPositionsByStrategy,
  makeClientOrderId,
  openStrategyGroups,
  paperErrorMessage,
  portfolioDisplay,
  strategyFilterOptions,
  toFrontendPosition,
  unrealizedPnl,
  validateExitQuantity,
} from "./portfolio";

const LOT = 65;

describe("makeClientOrderId", () => {
  it("is unique across calls (protects double clicks / retries)", () => {
    expect(makeClientOrderId()).not.toBe(makeClientOrderId());
    expect(makeClientOrderId("exec")).not.toBe(makeClientOrderId("exec"));
  });

  it("is prefixed and bounded to 64 chars", () => {
    const id = makeClientOrderId("exit");
    expect(id.startsWith("exit-")).toBe(true);
    expect(id.length).toBeLessThanOrEqual(64);
  });

  it("uses the Web Crypto CSPRNG, not Math.random", () => {
    const getRandomValues = vi.fn((arr) => {
      for (let i = 0; i < arr.length; i += 1) arr[i] = (i + 1) & 0xff;
      return arr;
    });
    const original = globalThis.crypto;
    vi.stubGlobal("crypto", { getRandomValues });
    try {
      const id = makeClientOrderId("exec");
      expect(getRandomValues).toHaveBeenCalled();
      // 16 bytes -> 32 hex chars after the "exec-" prefix
      expect(id).toBe("exec-0102030405060708090a0b0c0d0e0f10");
      expect(id).not.toMatch(/undefined|NaN/);
    } finally {
      if (original === undefined) vi.unstubAllGlobals();
      else vi.stubGlobal("crypto", original);
    }
  });

  it("fails safely (throws) when secure randomness is unavailable", () => {
    const original = globalThis.crypto;
    vi.stubGlobal("crypto", undefined);
    try {
      expect(() => makeClientOrderId("exit")).toThrow(/Secure random/);
    } finally {
      if (original === undefined) vi.unstubAllGlobals();
      else vi.stubGlobal("crypto", original);
    }
  });

  it("does not fall back to a predictable timestamp-only id", () => {
    const getRandomValues = vi.fn((arr) => arr.fill(0));
    const original = globalThis.crypto;
    vi.stubGlobal("crypto", { getRandomValues });
    try {
      const a = makeClientOrderId("exec");
      const b = makeClientOrderId("exec");
      // With real entropy collapsed to zero both ids are the same prefix+zeros,
      // proving the value derives from the CSPRNG output rather than Date.now().
      expect(a).toBe("exec-00000000000000000000000000000000");
      expect(a).toBe(b);
    } finally {
      if (original === undefined) vi.unstubAllGlobals();
      else vi.stubGlobal("crypto", original);
    }
  });
});

describe("paperErrorMessage", () => {
  it("surfaces the human message of a structured CODE: detail", () => {
    expect(paperErrorMessage({ response: { data: { detail: "MARKET_CLOSED: Market is shut" } } }))
      .toBe("Market is shut");
  });

  it("falls back to the default message when the detail has no human text", () => {
    expect(paperErrorMessage({ response: { data: { detail: "MARKET_CLOSED:" } } }))
      .toBe("Market is closed. Paper order was not executed.");
  });

  it("returns the raw detail when the code is unknown", () => {
    expect(paperErrorMessage({ message: "Some other failure" })).toBe("Some other failure");
  });

  it("returns the generic message when no detail is present", () => {
    expect(paperErrorMessage({})).toBe("The paper order could not be executed.");
  });
});

describe("toFrontendPosition", () => {
  it("maps a long backend position to the UI shape", () => {
    const p = toFrontendPosition({
      id: 7,
      symbol: "NIFTY",
      expiry: "2026-08-27",
      strike: 24350,
      option_type: "call",
      net_quantity: 2,
      average_entry_price: 125.25,
      lot_size: LOT,
      realized_pnl: 0,
      status: "open",
      strategy_execution_id: "abc123",
      strategy_tag: "Long Call",
      opened_at: "2026-08-16T04:00:00Z",
    });
    expect(p).toMatchObject({
      positionId: 7,
      id: "pos-7",
      type: "call",
      action: "buy",
      qty: 2,
      lotSize: LOT,
      entryPremium: 125.25,
      strategyName: "Long Call",
      executionId: "abc123",
      status: "open",
    });
  });

  it("derives action sell from a negative net quantity", () => {
    const p = toFrontendPosition({ id: 8, symbol: "NIFTY", expiry: "2026-08-27", strike: 24550, option_type: "call", net_quantity: -1, average_entry_price: 35.6, lot_size: LOT, realized_pnl: 0, status: "open", strategy_execution_id: null });
    expect(p.action).toBe("sell");
    expect(p.qty).toBe(1);
    expect(p.strategyName).toBe("Custom");
  });
});

describe("unrealizedPnl", () => {
  it("long: (price − avg) × qty × lot", () => {
    const pos = { action: "buy", entryPremium: 100, lotSize: LOT, qty: 2 };
    expect(unrealizedPnl(pos, 120)).toBe(20 * 2 * LOT);
  });

  it("short: (avg − price) × qty × lot", () => {
    const pos = { action: "sell", entryPremium: 100, lotSize: LOT, qty: 2 };
    expect(unrealizedPnl(pos, 90)).toBe(10 * 2 * LOT);
  });

  it("returns null (not 0) when no market mark is available", () => {
    expect(unrealizedPnl({ action: "buy", entryPremium: 100, lotSize: LOT, qty: 1 }, null)).toBeNull();
  });
});

describe("validateExitQuantity", () => {
  const pos = { qty: 5 };

  it("rejects zero / negative / non-integer quantities", () => {
    expect(validateExitQuantity(pos, 0).ok).toBe(false);
    expect(validateExitQuantity(pos, -1).ok).toBe(false);
    expect(validateExitQuantity(pos, 1.5).ok).toBe(false);
  });

  it("rejects quantities above the available position (insufficient)", () => {
    const r = validateExitQuantity(pos, 6);
    expect(r.ok).toBe(false);
    expect(r.error).toContain("Only 5 lot(s)");
  });

  it("allows partial exits", () => {
    expect(validateExitQuantity(pos, 2)).toEqual({ ok: true });
  });

  it("allows full exits", () => {
    expect(validateExitQuantity(pos, 5)).toEqual({ ok: true });
  });
});

describe("paperErrorMessage", () => {
  it("surfaces the human part of a structured backend error", () => {
    const err = { response: { data: { detail: "CHAIN_DATA_MISSING: Market data unavailable for NIFTY 24550 CALL (2026-08-27). Paper order was not executed." } } };
    expect(paperErrorMessage(err)).toContain("Market data unavailable");
  });

  it("uses the per-code default when the backend sends only the code", () => {
    const err = { response: { data: { detail: "INSUFFICIENT_POSITION: Only 1 lot(s) available to exit." } } };
    expect(paperErrorMessage(err)).toContain("Only 1 lot(s)");
    const codeOnly = { response: { data: { detail: "EXECUTION_FAILED: " } } };
    expect(paperErrorMessage(codeOnly)).toBe("The paper order could not be executed.");
  });

  it("passes through plain messages and falls back when nothing is usable", () => {
    expect(paperErrorMessage({ message: "Market is closed." })).toBe("Market is closed.");
    expect(paperErrorMessage(new Error("Network Error"))).toBe("Network Error");
    expect(paperErrorMessage({})).toBe("The paper order could not be executed.");
  });
});

describe("portfolioDisplay", () => {
  it("shapes a full backend summary with separate realized/unrealized", () => {
    const d = portfolioDisplay({
      summary: {
        starting_cash: 500000,
        available_cash: 491858.75,
        invested_value: 8141.25,
        realized_pnl: 1300,
        unrealized_pnl: null,
        total_pnl: 1300,
        open_position_count: 1,
        open_strategy_count: 1,
      },
    });
    expect(d.availableCash).toBe(491858.75);
    expect(d.realizedPnl).toBe(1300);
    expect(d.unrealizedPnl).toBeNull(); // marks come from the chain cache, never fabricated
    expect(d.totalPnl).toBe(1300);
    expect(d.openPositionCount).toBe(1);
  });

  it("handles an empty/missing portfolio (empty state)", () => {
    const d = portfolioDisplay(null);
    expect(d.startingCash).toBe(500000);
    expect(d.availableCash).toBeNull();
    expect(d.openPositionCount).toBe(0);
    expect(d.realizedPnl).toBe(0);
  });
});

describe("canTrade", () => {
  it("enables trading only when the market is verified open", () => {
    expect(canTrade({ status: "open" })).toBe(true);
    expect(canTrade({ status: "closed" })).toBe(false);
    expect(canTrade({ status: "unknown" })).toBe(false);
    expect(canTrade(null)).toBe(false);
    expect(canTrade(undefined)).toBe(false);
  });
});

describe("buildExecutionRequest", () => {
  it("is idempotent-shaped and maps builder legs to backend legs", () => {
    const req = buildExecutionRequest({
      symbol: "NIFTY",
      strategy: { name: "Bull Call Spread", id: "strat-9" },
      legs: [
        { type: "call", strike: 24350, expiry: "2026-08-27", action: "buy", qty: 1 },
        { type: "call", strike: 24550, expiry: "2026-08-27", action: "sell", qty: 1 },
      ],
      lotSize: LOT,
      multiplier: 1,
      startingCapital: 500000,
    });
    expect(req.client_order_id.length).toBeGreaterThanOrEqual(8);
    expect(req.strategy_tag).toBe("Bull Call Spread");
    expect(req.strategy_id).toBe("strat-9");
    expect(req.legs).toHaveLength(2);
    expect(req.legs[0]).toEqual({
      symbol: "NIFTY",
      expiration_date: "2026-08-27",
      strike_price: 24350,
      option_type: "call",
      action: "buy",
      quantity: 1,
      lot_size: LOT,
    });
  });

  it("scales quantity by the multiplier (contracts)", () => {
    const req = buildExecutionRequest({
      symbol: "NIFTY",
      strategy: null,
      legs: [{ type: "put", strike: 24000, expiry: "2026-08-27", action: "buy", qty: 2 }],
      lotSize: LOT,
      multiplier: 3,
      startingCapital: 500000,
    });
    expect(req.legs[0].quantity).toBe(6);
  });
});

describe("buildExitRequest", () => {
  it("carries an idempotency key and the requested quantity", () => {
    const req = buildExitRequest(2);
    expect(req.client_order_id.startsWith("exit-")).toBe(true);
    expect(req.quantity).toBe(2);
  });
});

describe("Phase 5.2.1 strategy filter", () => {
  const pos = (over) => ({
    positionId: over.id,
    id: `pos-${over.id}`,
    symbol: "NIFTY",
    type: "call",
    strike: over.strike,
    expiry: "2026-08-27",
    action: over.action ?? "buy",
    qty: 1,
    lotSize: 65,
    entryPremium: 100,
    strategyName: over.strategyName ?? "Custom",
    executionId: over.executionId ?? null,
    status: "open",
    currentLtp: over.currentLtp ?? null,
    unrealizedPnl: over.unrealizedPnl ?? null,
  });

  it("builds the dropdown from the currently-open strategy executions with counts", () => {
    const positions = [
      pos({ id: 1, executionId: "ex-a", strategyName: "Long Seagull", strike: 24350 }),
      pos({ id: 2, executionId: "ex-a", strategyName: "Long Seagull", strike: 24550 }),
      pos({ id: 3, executionId: "ex-b", strategyName: "Bull Put Spread", strike: 25100 }),
      pos({ id: 4, executionId: null, strategyName: "Custom", strike: 25200 }),
    ];
    const options = strategyFilterOptions(positions);
    expect(options).toEqual([
      { executionId: "ex-a", strategyName: "Long Seagull", count: 2 },
      { executionId: "ex-b", strategyName: "Bull Put Spread", count: 1 },
    ]);
  });

  it("filters by strategy_execution_id only (never by name string)", () => {
    const positions = [
      pos({ id: 1, executionId: "ex-a", strategyName: "Long Seagull", strike: 24350 }),
      pos({ id: 2, executionId: "ex-a", strategyName: "Long Seagull", strike: 24550 }),
      pos({ id: 3, executionId: "ex-b", strategyName: "Long Seagull", strike: 25100 }),
      pos({ id: 4, executionId: null, strategyName: "Standalone", strike: 25200 }),
    ];
    const onlyA = filterPositionsByStrategy(positions, "ex-a");
    expect(onlyA.map((p) => p.strike)).toEqual([24350, 24550]);
    const onlyB = filterPositionsByStrategy(positions, "ex-b");
    expect(onlyB.map((p) => p.strike)).toEqual([25100]);
    // A different execution with the SAME strategy name stays separate.
    expect(onlyA[0].executionId).not.toBe(onlyB[0].executionId);
  });

  it("returns everything for the ALL OPEN POSITIONS selection", () => {
    const positions = [
      pos({ id: 1, executionId: "ex-a", strategyName: "Long Seagull", strike: 24350 }),
      pos({ id: 2, executionId: null, strategyName: "Custom", strike: 25200 }),
    ];
    expect(filterPositionsByStrategy(positions, null)).toHaveLength(2);
    expect(filterPositionsByStrategy(positions, undefined)).toHaveLength(2);
    expect(filterPositionsByStrategy([], null)).toEqual([]);
  });

  it("groups the filtered set and exposes leg counts + mark totals", () => {
    const positions = [
      pos({ id: 1, executionId: "ex-a", strategyName: "Long Seagull", strike: 24350, currentLtp: 125.25, unrealizedPnl: 10 }),
      pos({ id: 2, executionId: "ex-a", strategyName: "Long Seagull", strike: 24550, currentLtp: 35.6, unrealizedPnl: -5 }),
      pos({ id: 3, executionId: "ex-b", strategyName: "Bull Put Spread", strike: 25100, currentLtp: 80, unrealizedPnl: 20 }),
    ];
    const groups = openStrategyGroups(filterPositionsByStrategy(positions, "ex-a"));
    expect(groups).toHaveLength(1);
    expect(groups[0]).toMatchObject({
      executionId: "ex-a",
      strategyName: "Long Seagull",
      isStrategy: true,
    });
    expect(groups[0].positions).toHaveLength(2); // legs count
    expect(groups[0].unrealized).toBe(5); // 10 − 5
  });
});
