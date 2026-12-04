import { describe, it, expect } from "vitest";
import {
  AMO_STATUS_LABELS,
  amoIdempotencyKey,
  amoLegIdentity,
  amoRequestSignature,
  amoStatusMessage,
  buildAmoRequest,
  buildExecutionRequest,
  buildExitRequest,
  canTrade,
  filterPositionsByStrategy,
  makeClientOrderId,
  openStrategyGroups,
  paperErrorMessage,
  portfolioDisplay,
  reconcileAmoLimits,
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

// ---- Issue #160: paper AMO request shaping and status copy ----

describe("buildAmoRequest", () => {
  const base = {
    symbol: "NIFTY",
    strategy: { name: "Bull Call Spread", id: "strat-9" },
    legs: [
      { id: "l1", type: "call", strike: 24350, expiry: "2026-08-27", action: "buy", qty: 1 },
      { id: "l2", type: "call", strike: 24550, expiry: "2026-08-27", action: "sell", qty: 1 },
    ],
    lotSize: LOT,
    multiplier: 1,
    startingCapital: 500000,
    limitPrices: { l1: "40.5", l2: "18" },
  };

  it("carries a unique amo- client order id and a per-leg limit price", () => {
    const req = buildAmoRequest(base);
    expect(req.client_order_id.startsWith("amo-")).toBe(true);
    expect(req.order_type).toBe("LIMIT");
    expect(req.time_in_force).toBe("DAY");
    expect(req.legs.map((l) => l.limit_price)).toEqual([40.5, 18]);
    expect(buildAmoRequest(base).client_order_id).not.toBe(req.client_order_id);
  });

  it("reuses a caller-supplied client order id so a retried queue is not a second order", () => {
    const req = buildAmoRequest({ ...base, clientOrderId: "amo-review-7" });
    expect(req.client_order_id).toBe("amo-review-7");
  });

  it("never invents a limit price for a leg the user left blank", () => {
    const req = buildAmoRequest({ ...base, limitPrices: { l1: "", l2: "18" } });
    expect(req.legs[0].limit_price).toBeUndefined();
    expect(req.legs[1].limit_price).toBe(18);
  });
});

describe("amoStatusMessage / AMO_STATUS_LABELS", () => {
  it("labels every lifecycle state", () => {
    for (const status of ["QUEUED", "PROCESSING", "FILLED", "REJECTED", "EXPIRED", "CANCELLED"]) {
      expect(AMO_STATUS_LABELS[status]).toBeTruthy();
      expect(amoStatusMessage({ status })).toBeTruthy();
    }
  });

  it("states that a queued AMO is unexecuted and unfilled", () => {
    const msg = amoStatusMessage({ status: "QUEUED" }).toLowerCase();
    expect(msg).toContain("not executed");
    expect(msg).not.toContain("filled at");
  });

  it("explains an unmet limit on the QUEUED state that actually persists it", () => {
    const msg = amoStatusMessage({ status: "QUEUED", failure_code: "AMO_LIMIT_NOT_MET" }).toLowerCase();
    expect(msg).toContain("limit");
    expect(msg).not.toContain("amo_limit_not_met");
  });

  it("describes an EXPIRED AMO as a closed validity window, not a limit miss", () => {
    const msg = amoStatusMessage({ status: "EXPIRED", failure_code: "AMO_LIMIT_NOT_MET" }).toLowerCase();
    expect(msg).toContain("expir");
    expect(msg).not.toContain("limit");
    expect(msg).not.toContain("amo_");
  });
});

// Issue #160: a retried queue must not replay a superseded ticket.

describe("amoRequestSignature / amoIdempotencyKey", () => {
  const amoArgs = (over = {}) => ({
    symbol: "NIFTY",
    strategy: { name: "Bull Call Spread", id: "strat-9" },
    legs: [
      { id: "l1", type: "call", strike: 24350, expiry: "2026-08-27", action: "buy", qty: 1 },
      { id: "l2", type: "call", strike: 24550, expiry: "2026-08-27", action: "sell", qty: 1 },
    ],
    lotSize: LOT,
    multiplier: 1,
    startingCapital: 500000,
    limitPrices: { l1: "40.5", l2: "18" },
    ...over,
  });
  const amo = (over = {}) => buildAmoRequest(amoArgs(over));

  it("ignores the client order id, so a retry of the same ticket matches", () => {
    expect(amoRequestSignature(amo())).toBe(amoRequestSignature(amo()));
    const req = amo();
    expect(amoRequestSignature({ ...req, client_order_id: "amo-other-1" })).toBe(amoRequestSignature(req));
  });

  it("changes when any material field of the ticket changes", () => {
    const sign = (mutate) => {
      const req = JSON.parse(JSON.stringify(amo()));
      mutate(req);
      return amoRequestSignature(req);
    };
    const base = amoRequestSignature(amo());
    const mutations = [
      (r) => { r.symbol = "BANKNIFTY"; },
      (r) => { r.legs[0].strike_price = 24400; },
      (r) => { r.legs[0].expiration_date = "2026-09-24"; },
      (r) => { r.legs[0].option_type = "put"; },
      (r) => { r.legs[0].action = "sell"; },
      (r) => { r.legs[0].quantity = 2; },
      (r) => { r.legs[0].limit_price = 41; },
      (r) => { r.legs.pop(); },
    ];
    for (const mutate of mutations) expect(sign(mutate)).not.toBe(base);
  });

  it("reuses the key for a retry of the unchanged request", () => {
    const first = amoIdempotencyKey(null, amo());
    expect(first.id.startsWith("amo-")).toBe(true);
    expect(amoIdempotencyKey(first, amo())).toEqual(first);
  });

  it("mints a fresh key after a failed submit and a leg edit, so the original AMO cannot replay", () => {
    // 1. review + submit; the backend rejects/drops the response.
    const reviewed = amo();
    const failedRef = amoIdempotencyKey(null, reviewed);
    reviewed.client_order_id = failedRef.id;

    // 2. a plain network retry of the SAME ticket keeps the key (backend replays it).
    const retryRef = amoIdempotencyKey(failedRef, amo());
    expect(retryRef.id).toBe(failedRef.id);

    // 3. the user edits a leg (strike + limit) before retrying.
    const edited = amo({ legs: [
      { id: "l1", type: "call", strike: 24400, expiry: "2026-08-27", action: "buy", qty: 1 },
      { id: "l2", type: "call", strike: 24550, expiry: "2026-08-27", action: "sell", qty: 1 },
    ], limitPrices: { l1: "55.5", l2: "18" } });
    const editedRef = amoIdempotencyKey(failedRef, edited);
    expect(editedRef.signature).not.toBe(failedRef.signature);
    expect(editedRef.id).not.toBe(failedRef.id);

    // 4. retrying the edited ticket reuses the edited ticket's own key.
    expect(amoIdempotencyKey(editedRef, edited)).toEqual(editedRef);
    // 5. and it can never fall back to the superseded key.
    expect(amoIdempotencyKey(editedRef, edited).id).not.toBe(failedRef.id);
  });
});

describe("reconcileAmoLimits / amoLegIdentity", () => {
  const identityArgs = { symbol: "NIFTY", lotSize: LOT, multiplier: 1 };
  const reconcile = ({ prices, identities, legs }) =>
    reconcileAmoLimits({
      prices,
      identities,
      legs,
      legIdentity: (l) => amoLegIdentity(l, identityArgs),
      legPrice: (l) => l.price,
    });
  const legs = () => [
    { id: "l1", expiry: "2026-08-27", type: "call", strike: 24350, action: "buy", qty: 1, price: 40.5 },
    { id: "l2", expiry: "2026-08-27", type: "call", strike: 24550, action: "sell", qty: 1, price: 18 },
  ];
  const seeded = () => reconcile({ prices: {}, identities: {}, legs: legs() });

  it("seeds each leg from its OWN chain price", () => {
    expect(seeded().prices).toEqual({ l1: "40.5", l2: "18" });
  });

  it("keeps what the user typed while the leg is unchanged (including a blank)", () => {
    const seed = seeded();
    const typed = { l1: "41.25", l2: "" };
    const again = reconcile({ prices: typed, identities: seed.identities, legs: legs() });
    expect(again.prices).toEqual(typed);
    expect(again.identities).toEqual(seed.identities);
  });

  it("re-seeds from the new strike's own price when the strike changes", () => {
    const seed = seeded();
    const edited = legs();
    edited[0] = { ...edited[0], strike: 24400, price: 55.5 };
    const out = reconcile({ prices: { l1: "41.25", l2: "17.5" }, identities: seed.identities, legs: edited });
    expect(out.prices.l1).toBe("55.5");
    expect(out.prices.l2).toBe("17.5"); // untouched leg keeps the typed price
  });

  it("re-seeds on expiry, side, quantity and multiplier changes", () => {
    const seed = seeded();
    const cases = [
      { ...legs()[0], expiry: "2026-09-24", price: 61 },
      { ...legs()[0], action: "sell", price: 39 },
      { ...legs()[0], qty: 2, price: 44 },
    ];
    for (const editedLeg of cases) {
      const out = reconcile({ prices: { l1: "41.25" }, identities: seed.identities, legs: [editedLeg] });
      expect(out.prices.l1).toBe(String(editedLeg.price));
    }
    // The same leg priced under a different multiplier is a different position size.
    const scaled = reconcileAmoLimits({
      prices: { l1: "41.25" },
      identities: seed.identities,
      legs: [legs()[0]],
      legIdentity: (l) => amoLegIdentity(l, { ...identityArgs, multiplier: 2 }),
      legPrice: (l) => l.price,
    });
    expect(scaled.prices.l1).toBe("40.5");
  });

  it("seeds an added leg and drops a removed one", () => {
    const seed = seeded();
    const withThird = [...legs(), { id: "l3", expiry: "2026-08-27", type: "call", strike: 24200, action: "buy", qty: 1, price: 62 }];
    const added = reconcile({ prices: { ...seed.prices, l1: "45" }, identities: seed.identities, legs: withThird });
    expect(added.prices).toEqual({ l1: "45", l2: "18", l3: "62" });

    const removed = reconcile({ prices: added.prices, identities: added.identities, legs: [legs()[0]] });
    expect(Object.keys(removed.prices)).toEqual(["l1"]);
    expect(removed.prices.l1).toBe("45");
    expect(removed.identities.l2).toBeUndefined();
  });

  it("never carries a price to an instrument without a chain price", () => {
    const seed = seeded();
    const moved = [{ ...legs()[0], strike: 25000, price: null }];
    const out = reconcile({ prices: { l1: "41.25" }, identities: seed.identities, legs: moved });
    expect(out.prices.l1).toBe("");
  });

  it("treats the underlying as part of a leg's identity", () => {
    expect(amoLegIdentity(legs()[0], identityArgs)).not.toBe(
      amoLegIdentity(legs()[0], { ...identityArgs, symbol: "BANKNIFTY" })
    );
  });
});
