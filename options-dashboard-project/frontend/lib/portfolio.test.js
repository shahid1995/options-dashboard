import { describe, it, expect, vi } from "vitest";
import {
  AMO_STATUS_LABELS,
  amoCardTiming,
  amoIdempotencyKey,
  amoLegIdentity,
  amoLimitsPresent,
  amoMarketVerifiedClosed,
  amoQueueErrorMessage,
  amoQueueNotice,
  amoQueueOutcome,
  amoRequestSignature,
  amoStatusMessage,
  buildAmoRequest,
  buildExecutionRequest,
  buildExitRequest,
  canTrade,
  dispatchReviewedConfirm,
  filterPositionsByStrategy,
  makeClientOrderId,
  openStrategyGroups,
  paperErrorMessage,
  portfolioDisplay,
  reconcileAmoLimits,
  resolveReviewedExecution,
  reviewPanelTiming,
  sameAmoLimitPrices,
  strategyFilterOptions,
  toFrontendPosition,
  unrealizedPnl,
  validateExitQuantity,
} from "./portfolio";
// Generated from the REAL backend parser (CPython 3.12.3, the project runtime)
// and consumed by backend/tests/test_amo_expiry_parity.py too. The AMO expiry
// mirror in portfolio.js must agree with it, or the two can drift silently.
import amoExpiryParity from "../../backend/tests/fixtures/amo_expiry_parity.json";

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

  it("carries the resolved client order id and a per-leg limit price", () => {
    const req = buildAmoRequest({ ...base, clientOrderId: "amo-review-1" });
    expect(req.client_order_id).toBe("amo-review-1");
    expect(req.order_type).toBe("LIMIT");
    expect(req.time_in_force).toBe("DAY");
    expect(req.legs.map((l) => l.limit_price)).toEqual([40.5, 18]);
  });

  it("never mints a key itself — the key is resolved once from the ticket's contents", () => {
    // Without a supplied key the request is content-only, so `queueAmo` can
    // derive the key first and build the wire request with it: no generated id
    // is ever discarded or overwritten after the build.
    expect(buildAmoRequest(base).client_order_id).toBeNull();
    const keyed = buildAmoRequest({ ...base, clientOrderId: "amo-resolved-9" });
    expect(keyed.client_order_id).toBe("amo-resolved-9");
    // Two builds of the same keyed ticket carry the SAME id (no second mint).
    expect(buildAmoRequest({ ...base, clientOrderId: "amo-resolved-9" })).toEqual(keyed);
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

// The card's timing line used to read "Queued … · expires …" for every state,
// so a filled/expired/cancelled record still looked like it was waiting.
describe("amoCardTiming", () => {
  it("reads forward while the record is still pending", () => {
    expect(amoCardTiming({ status: "QUEUED" })).toEqual({
      lead: "Queued for",
      validity: "DAY validity ends",
    });
    expect(amoCardTiming({ status: "PROCESSING" })).toEqual({
      lead: "Processing from",
      validity: "DAY validity ends",
    });
  });

  it("never describes a terminal record as still queued", () => {
    for (const status of ["FILLED", "REJECTED", "EXPIRED", "CANCELLED"]) {
      const timing = amoCardTiming({ status });
      expect(timing.lead).toBe("Scheduled for");
      expect(timing.validity).toBe("DAY validity to");
      expect(timing.lead.toLowerCase()).not.toContain("queued");
    }
  });

  it("tolerates a missing record", () => {
    expect(amoCardTiming(null).lead).toBe("Scheduled for");
    expect(amoCardTiming(undefined).lead).toBe("Scheduled for");
  });
});

// Issue #160: a replayed client_order_id returns the record's REAL state, so a
// queue response must never describe a terminal order as freshly queued.
describe("amoQueueOutcome", () => {
  it("is a fresh queue only for QUEUED with the scheduled session", () => {
    expect(
      amoQueueOutcome({ status: "QUEUED", session_date: "2026-09-07" })
    ).toEqual({ outcome: "fresh", notice: null });
    expect(amoQueueNotice({ status: "QUEUED", session_date: "2026-09-07" })).toBeNull();
  });

  it("reports the lifecycle state for every recognised status and asks for a new id", () => {
    for (const status of ["PROCESSING", "FILLED", "REJECTED", "EXPIRED", "CANCELLED"]) {
      const result = amoQueueOutcome({ status, session_date: "2026-09-07" });
      expect(result.outcome).toBe("replay");
      expect(result.notice.toLowerCase()).toContain(AMO_STATUS_LABELS[status].toLowerCase());
      expect(result.notice.toLowerCase()).not.toContain("amo queued");
      expect(result.notice.toLowerCase()).toContain("new client order id");
    }
  });

  it("never calls a cancelled record queued, and never implies it can still fill", () => {
    const msg = amoQueueOutcome({ status: "CANCELLED", session_date: "2026-09-07" })
      .notice.toLowerCase();
    expect(msg).toContain("cancelled");
    expect(msg).not.toContain("will fill");
    expect(msg).toContain("nothing was queued now");
  });

  it("treats a missing, unknown or malformed status as unconfirmed", () => {
    for (const row of [
      undefined,
      null,
      {},
      { status: "" },
      { status: "WEIRD" },
      { status: "queued" },
      { status: 42 },
    ]) {
      const result = amoQueueOutcome(row);
      expect(result.outcome).toBe("unconfirmed");
      expect(result.notice.toLowerCase()).toContain(
        "could not confirm whether the amo was queued"
      );
      expect(result.notice).toContain("Scheduled AMO");
      // Never a success announcement, and never a claim that a new id is safe.
      expect(result.notice.toLowerCase()).not.toContain("amo queued in strikenova");
    }
  });

  it("accepts a canonical YYYY-MM-DD session, including leap day", () => {
    for (const session of [
      "2026-09-07", // ordinary date
      "2028-02-29", // leap day
      "2024-02-29", // leap day in a leap year
      "2026-02-28", // February in a non-leap year
      "2026-03-01", // adjacent non-leap-year date
      "2026-12-31",
      "2026-01-01",
    ]) {
      expect(amoQueueOutcome({ status: "QUEUED", session_date: session })).toEqual({
        outcome: "fresh",
        notice: null,
      });
    }
  });

  it("accepts the lower boundary of the supported four-digit year domain", () => {
    // `Date.UTC` remaps years 0-99 to 1900-1999, so a Date round-trip would
    // reject these otherwise valid Gregorian dates. 0001-01-01 is the lowest
    // supported session date and 0099-12-31 is the last date below the remap.
    for (const session of [
      "0001-01-01",
      "0001-02-28",
      "0001-12-31",
      "0099-12-31",
      "0400-02-29", // century that IS a Gregorian leap year
      "2000-02-29",
    ]) {
      expect(amoQueueOutcome({ status: "QUEUED", session_date: session })).toEqual({
        outcome: "fresh",
        notice: null,
      });
    }
  });

  it("rejects year 0000 and impossible days at the year-domain boundaries", () => {
    for (const session of [
      "0000-01-01", // year zero is outside the supported domain
      "0000-02-29",
      "0001-02-29", // year 1 is not a leap year
      "0099-04-31",
      "0099-13-01",
      "0100-02-29", // century that is NOT a Gregorian leap year
      "1900-02-29",
      "2100-02-29",
      "0001-00-10",
      "0001-01-00",
    ]) {
      const result = amoQueueOutcome({ status: "QUEUED", session_date: session });
      expect(result.outcome).toBe("unconfirmed");
      expect(result.notice.toLowerCase()).toContain(
        "could not confirm whether the amo was queued"
      );
    }
  });

  it("rejects any QUEUED session that is not a real canonical date", () => {
    const invalid = [
      "not-a-date",
      "2026-02-30", // impossible day, not normalized to March 2
      "2026-02-29", // not a leap year
      "2026-04-31",
      "2026-13-01", // invalid month
      "2026-00-10",
      "2026-01-00", // invalid day
      "2026-01-32",
      "2026-9-7", // unpadded
      "2026-09-07T00:00:00Z", // timestamp
      "2026-09-07T00:00:00.000Z",
      "2026/09/07",
      "07-09-2026",
      " 2026-09-07", // leading whitespace
      "2026-09-07 ", // trailing whitespace
      "\t2026-09-07",
      "", // empty
      "   ", // whitespace only
      20260907, // number
      null,
      undefined,
      ["2026-09-07"],
      new Date("2026-09-07T00:00:00Z"),
      { date: "2026-09-07" },
      true,
    ];
    for (const session of invalid) {
      const result = amoQueueOutcome({ status: "QUEUED", session_date: session });
      expect(result.outcome).toBe("unconfirmed");
      expect(result.notice.toLowerCase()).toContain(
        "could not confirm whether the amo was queued"
      );
      expect(result.notice.toLowerCase()).not.toContain("amo queued in strikenova");
    }
  });

  it("keeps replay classification independent of the session date", () => {
    // A recognised lifecycle status is a replay whatever session_date holds; the
    // date is only proof for a fresh QUEUED response.
    for (const session of [undefined, "2026-02-30", "not-a-date"]) {
      expect(amoQueueOutcome({ status: "FILLED", session_date: session }).outcome).toBe(
        "replay"
      );
    }
  });

  it("keeps amoQueueNotice as the text view of the same classification", () => {
    expect(amoQueueNotice({ status: "FILLED", session_date: "2026-09-07" })).toContain(
      "Filled"
    );
    expect(amoQueueNotice(null)).toContain("could not confirm whether the AMO was queued");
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
      (r) => { r.strategy_tag = "Custom"; },
      (r) => { r.strategy_id = "strat-10"; },
      (r) => { r.starting_capital = 250000; },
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

  it("never signs an absent lot size as an explicit zero", () => {
    // `Number(null)` is 0, so a missing lot size used to sign identically to a
    // literal 0. The backend rejects both (lot_size must be >= 1), but the
    // signature must not claim two different inputs are the same ticket.
    const req = amo();
    const clone = (lotSize) => {
      const copy = JSON.parse(JSON.stringify(req));
      if (lotSize === undefined) delete copy.legs[0].lot_size;
      else copy.legs[0].lot_size = lotSize;
      return copy;
    };
    expect(amoRequestSignature(clone(null))).toBe(amoRequestSignature(clone(undefined)));
    expect(amoRequestSignature(clone(null))).not.toBe(amoRequestSignature(clone(0)));
    expect(amoRequestSignature(req)).not.toBe(amoRequestSignature(clone(null)));
  });

  it("treats strategy tag/id and starting capital as material, each on its own", () => {
    // All three are persisted on the AMO row, so changing only one of them must
    // mint a NEW key: reusing it would make the backend replay the earlier AMO.
    const first = amoIdempotencyKey(null, amo());
    const changed = [
      amo({ strategy: { name: "Custom", id: "strat-9" } }), // tag only
      amo({ strategy: { name: "Bull Call Spread", id: "strat-10" } }), // id only
      amo({ strategy: null }), // no strategy at all
      amo({ startingCapital: 250000 }), // capital only
    ];
    for (const request of changed) {
      const ref = amoIdempotencyKey(first, request);
      expect(ref.signature).not.toBe(first.signature);
      expect(ref.id).not.toBe(first.id);
    }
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

  it("mirrors the backend normalizations, so an equivalent ticket keeps its key", () => {
    // The backend trims/uppercases the symbol, treats a falsy strategy tag as
    // "Custom", rounds prices to 6 dp, uppercases the option type, lowercases
    // the action and stores integer quantities. None of that is material, so
    // the signature must not mint a new key for it.
    const base = amo();
    const same = JSON.parse(JSON.stringify(base));
    same.symbol = " nifty ";
    same.starting_capital = 500000.0000000004;
    same.legs[0].symbol = "nifty ";
    same.legs[0].option_type = "CALL";
    same.legs[0].action = "BUY";
    same.legs[0].strike_price = 24350.000000000004;
    same.legs[0].limit_price = 40.500000000001;
    same.legs[0].expiration_date = " 2026-08-27 ";
    expect(amoRequestSignature(same)).toBe(amoRequestSignature(base));
    const previous = { id: "amo-unchanged", signature: amoRequestSignature(base) };
    expect(amoIdempotencyKey(previous, same).id).toBe("amo-unchanged");
    // Both falsy tags are the backend's "Custom": equivalent, not material.
    const blankTag = amo();
    blankTag.strategy_tag = "";
    const nullTag = amo();
    nullTag.strategy_tag = null;
    expect(amoRequestSignature(blankTag)).toBe(amoRequestSignature(nullTag));
  });

  it("treats every backend-material field as material, including leg order", () => {
    const sign = (mutate) => {
      const req = JSON.parse(JSON.stringify(amo()));
      mutate(req);
      return amoRequestSignature(req);
    };
    const base = amoRequestSignature(amo());
    const mutations = [
      (r) => { r.legs[0].lot_size = LOT + 1; }, // persisted per leg
      (r) => { r.legs.reverse(); }, // leg order is material
      (r) => { r.legs[0].limit_price = null; }, // a dropped limit is a different ticket
      (r) => { r.legs[0].strike_price = 24350.000002; }, // differs above 6 dp
      (r) => { r.starting_capital = 500000.000002; }, // differs above 6 dp
    ];
    for (const mutate of mutations) expect(sign(mutate)).not.toBe(base);
  });
});

describe("AMO expiry parity (shared backend fixture)", () => {
  // The signature's 7th element is the legs array; each leg's 2nd element is
  // the normalized expiration date the backend would store.
  const signatureFor = (expiration_date) =>
    amoRequestSignature({ legs: [{ expiration_date }] });
  const signedExpiry = (expiration_date) =>
    JSON.parse(signatureFor(expiration_date))[6][0][1];

  const accepted = amoExpiryParity.cases.filter((c) => c.expected !== null);
  const rejected = amoExpiryParity.cases.filter((c) => c.expected === null);

  it("covers accepted and rejected forms in the shared fixture", () => {
    expect(accepted.length).toBeGreaterThan(0);
    expect(rejected.length).toBeGreaterThan(0);
  });

  it("signs exactly the backend material identity for every fixture case", () => {
    // `material` is paper_amo._material_leg(leg)[1] — the value the backend
    // stores and compares. The signature must reproduce it verbatim, both for
    // accepted spellings and for the raw text the backend keeps on rejection.
    for (const { input, material } of [
      ...amoExpiryParity.cases,
      ...amoExpiryParity.whitespace_cases,
    ]) {
      expect(signedExpiry(input)).toBe(material);
    }
  });

  it("signs every accepted form as the canonical date the backend parses", () => {
    for (const { input, expected } of accepted) {
      expect(signedExpiry(input)).toBe(expected);
    }
  });

  it("yields ONE signature for every spelling of the same expiry", () => {
    // A basic, week-date or week-only spelling of a date is the SAME order, so
    // it can never mint a second idempotency key for it.
    for (const { input, expected } of accepted) {
      expect(signatureFor(input)).toBe(signatureFor(expected));
    }
  });

  it("keeps every rejected form distinct instead of collapsing it into a valid date", () => {
    // The backend refuses these at queue time (`_iso_or_none` -> None), so none
    // of them may sign as a canonical date and two distinct rejects may not
    // share a signature.
    const canonical = new Set(accepted.map((c) => c.expected));
    for (const { input } of rejected) {
      expect(signedExpiry(input)).toBe(input);
      expect(canonical.has(signedExpiry(input))).toBe(false);
    }
    const signatures = rejected.map(({ input }) => signatureFor(input));
    expect(new Set(signatures).size).toBe(signatures.length);
  });

  it("leaves the canonical UI form unchanged", () => {
    expect(signedExpiry("2026-01-02")).toBe("2026-01-02");
  });

  it("does not reframe a whitespace-padded week spelling as a calendar date", () => {
    // Regression: the signature trimmed BEFORE parsing, so it signed
    // " 2026-W01-5 " as 2026-01-02 while the backend's material stays the
    // stripped text (the parser refuses padded input). Padding a canonical
    // spelling still shares the canonical identity, exactly like the backend.
    expect(signedExpiry(" 2026-W01-5 ")).toBe("2026-W01-5");
    expect(signatureFor(" 2026-W01-5 ")).not.toBe(signatureFor("2026-01-02"));
    expect(signedExpiry(" 2026-01-02 ")).toBe("2026-01-02");
    expect(signatureFor(" 2026-01-02 ")).toBe(signatureFor("2026-01-02"));
    expect(signedExpiry(" 2026-02-30 ")).toBe("2026-02-30");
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

// Issue #160 (review intent): a reviewed AMO must never degrade into an
// immediate execution when the market state changes under an open review.
describe("resolveReviewedExecution / dispatchReviewedConfirm", () => {
  const CLOSED = { status: "closed" };
  const OPEN = { status: "open" };
  const dispatch = (resolution, spies) => dispatchReviewedConfirm(resolution, spies);

  it("routes an AMO review opened on a verified-closed market to the queue", () => {
    const queueAmo = vi.fn();
    const confirmExecute = vi.fn();
    dispatch(resolveReviewedExecution({ reviewTiming: "amo", marketStatus: CLOSED }), {
      queueAmo,
      confirmExecute,
    });
    expect(queueAmo).toHaveBeenCalledTimes(1);
    expect(confirmExecute).not.toHaveBeenCalled();
  });

  it("closes an AMO review whose market reopens before confirmation, and NEVER calls confirmExecute", () => {
    // 1. the user opens the review while the server verifies the market closed.
    const opened = resolveReviewedExecution({ reviewTiming: "amo", marketStatus: CLOSED });
    expect(opened.action).toBe("amo");

    // 2. the market flips to OPEN while the panel is still on screen.
    const queueAmo = vi.fn();
    const confirmExecute = vi.fn();
    dispatch(resolveReviewedExecution({ reviewTiming: "amo", marketStatus: OPEN }), {
      queueAmo,
      confirmExecute,
    });

    // 3. confirming that review must neither queue an AMO nor fall through to
    //    an immediate execution, and must never be converted to a regular one.
    expect(confirmExecute).not.toHaveBeenCalled();
    expect(queueAmo).not.toHaveBeenCalled();
  });

  it("never falls back to a regular review when the status is unverifiable", () => {
    const confirmExecute = vi.fn();
    const queueAmo = vi.fn();
    const states = [
      { marketStatus: null },
      { marketStatus: CLOSED, marketStatusError: true },
      { marketStatus: { status: "unknown" } },
    ];
    for (const state of states) {
      const resolution = resolveReviewedExecution({ reviewTiming: "amo", ...state });
      expect(resolution.action).toBe("invalidated");
      dispatch(resolution, { queueAmo, confirmExecute });
    }
    expect(confirmExecute).not.toHaveBeenCalled();
    expect(queueAmo).not.toHaveBeenCalled();
  });

  it("lets a regular review continue on its own gated execution path", () => {
    const confirmExecute = vi.fn();
    const queueAmo = vi.fn();
    for (const marketStatus of [CLOSED, OPEN, null]) {
      dispatch(resolveReviewedExecution({ reviewTiming: "regular", marketStatus }), {
        queueAmo,
        confirmExecute,
      });
    }
    expect(confirmExecute).toHaveBeenCalledTimes(3);
    expect(queueAmo).not.toHaveBeenCalled();
  });
});

// The AMO selector and the review gate must share ONE verified-closed test: an
// `unknown`, missing or errored market read is not closed, so it must never
// offer an AMO that the review (or the confirm) would then refuse.
describe("amoMarketVerifiedClosed", () => {
  it("is true only for a server status verified as closed", () => {
    expect(amoMarketVerifiedClosed({ marketStatus: { status: "closed" } })).toBe(true);
  });

  it("refuses open, unknown, missing and errored market reads", () => {
    expect(amoMarketVerifiedClosed({ marketStatus: { status: "open" } })).toBe(false);
    expect(amoMarketVerifiedClosed({ marketStatus: { status: "unknown" } })).toBe(false);
    expect(amoMarketVerifiedClosed({ marketStatus: null })).toBe(false);
    expect(amoMarketVerifiedClosed({})).toBe(false);
    expect(amoMarketVerifiedClosed()).toBe(false);
    // A read that WAS closed but can no longer be verified is not closed.
    expect(
      amoMarketVerifiedClosed({ marketStatus: { status: "closed" }, marketStatusError: true })
    ).toBe(false);
  });

  it("agrees with the review-open gate and the confirm resolution in every state", () => {
    const states = [
      { marketStatus: { status: "closed" } },
      { marketStatus: { status: "open" } },
      { marketStatus: { status: "unknown" } },
      { marketStatus: { status: "pre-open" } },
      { marketStatus: null },
      {},
      { marketStatus: { status: "closed" }, marketStatusError: true },
    ];
    for (const state of states) {
      const closed = amoMarketVerifiedClosed(state);
      // `openReview` refuses exactly when this predicate is false…
      expect(closed).toBe(!(state.marketStatusError || state.marketStatus?.status !== "closed"));
      // …and a confirmed review resolves to an AMO only for the same states.
      const resolution = resolveReviewedExecution({ reviewTiming: "amo", ...state });
      expect(resolution.action).toBe(closed ? "amo" : "invalidated");
    }
  });
});

// The queue action and the review panel's execute eligibility both use this,
// so the panel can never enable confirmation for limits the queue would reject.
describe("amoLimitsPresent", () => {
  const legs = [{ id: "l1" }, { id: "l2" }];

  it("is true when every leg carries a positive LIMIT price", () => {
    expect(amoLimitsPresent(legs, { l1: "40.5", l2: "18" })).toBe(true);
    expect(amoLimitsPresent(legs, { l1: 40.5, l2: 18 })).toBe(true);
    expect(amoLimitsPresent(legs, { l1: "0.05", l2: 1 })).toBe(true);
  });

  it("is false when any leg's price is missing, zero, negative or not a number", () => {
    expect(amoLimitsPresent(legs, { l1: "40.5" })).toBe(false);
    expect(amoLimitsPresent(legs, { l1: "40.5", l2: "0" })).toBe(false);
    expect(amoLimitsPresent(legs, { l1: "-1", l2: "18" })).toBe(false);
    expect(amoLimitsPresent(legs, { l1: "40.5", l2: "" })).toBe(false);
    expect(amoLimitsPresent(legs, { l1: "40.5", l2: "abc" })).toBe(false);
    expect(amoLimitsPresent(legs, null)).toBe(false);
    expect(amoLimitsPresent(legs)).toBe(false);
  });

  it("covers every leg of a multi-leg ticket and only the legs in the ticket", () => {
    const three = [...legs, { id: "l3" }];
    expect(amoLimitsPresent(three, { l1: "1", l2: "2", l3: "3" })).toBe(true);
    expect(amoLimitsPresent(three, { l1: "1", l2: "2" })).toBe(false);
    // A price keyed to a leg that is not in the ticket cannot complete it.
    expect(amoLimitsPresent([{ id: "l1" }], { l2: "5" })).toBe(false);
  });

  it("is vacuously true for an empty ticket, as `every` always was", () => {
    // The queue action still refuses an empty ticket on `legs.length` first, and
    // the panel's `structural.valid` already disables its button.
    expect(amoLimitsPresent([], {})).toBe(true);
  });
});

describe("sameAmoLimitPrices", () => {
  it("treats identical contents as unchanged regardless of key order", () => {
    expect(sameAmoLimitPrices({ l1: "40.5", l2: "18" }, { l2: "18", l1: "40.5" })).toBe(true);
    expect(sameAmoLimitPrices({}, {})).toBe(true);
    expect(sameAmoLimitPrices(undefined, {})).toBe(true);
  });

  it("detects an edited price, an added leg and a removed leg", () => {
    expect(sameAmoLimitPrices({ l1: "40.5" }, { l1: "41" })).toBe(false);
    expect(sameAmoLimitPrices({ l1: "40.5" }, { l1: "40.5", l2: "18" })).toBe(false);
    expect(sameAmoLimitPrices({ l1: "40.5", l2: "18" }, { l1: "40.5" })).toBe(false);
    // A blank string is a real, distinct value (never equal to a missing leg).
    expect(sameAmoLimitPrices({ l1: "" }, {})).toBe(false);
  });
});

// A React state updater may be replayed (StrictMode, concurrent re-render), so
// the reconciliation must be pure: same inputs in, identical result out, and
// never a mutation of the maps it was handed.
describe("reconcileAmoLimits purity", () => {
  const identityArgs = { symbol: "NIFTY", lotSize: LOT, multiplier: 1 };
  const legs = [
    { id: "l1", expiry: "2026-08-27", type: "call", strike: 24350, action: "buy", qty: 1, price: 40.5 },
    { id: "l2", expiry: "2026-08-27", type: "call", strike: 24550, action: "sell", qty: 1, price: 18 },
  ];
  const run = (prices, identities, currentLegs = legs) =>
    reconcileAmoLimits({
      prices,
      identities,
      legs: currentLegs,
      legIdentity: (l) => amoLegIdentity(l, identityArgs),
      legPrice: (l) => l.price,
    });

  it("returns the same result when the same reconciliation is replayed", () => {
    const typed = { l1: "41.25", l2: "" };
    const first = run(typed, {});
    const replayed = run(typed, {});
    expect(replayed).toEqual(first);
  });

  it("never mutates the price or identity maps it was given", () => {
    const prices = { l1: "41.25", l2: "" };
    const identities = { l1: "stale-identity", l2: "stale-identity" };
    const pricesBefore = { ...prices };
    const identitiesBefore = { ...identities };
    run(prices, identities);
    expect(prices).toEqual(pricesBefore);
    expect(identities).toEqual(identitiesBefore);
  });

  it("is a no-op when replayed against its own committed output", () => {
    const first = run({}, {});
    const replay = run(first.prices, first.identities);
    expect(replay).toEqual(first);
    expect(sameAmoLimitPrices(replay.prices, first.prices)).toBe(true);
  });

  it("keeps a typed price on its own leg when the other leg is replaced", () => {
    const seeded = run({}, {});
    const replaced = [legs[0], { ...legs[1], strike: 24600, price: 22, id: "l2" }];
    const out = run({ l1: "41.25", l2: "19.75" }, seeded.identities, replaced);
    expect(out.prices.l1).toBe("41.25"); // untouched leg keeps the user's price
    expect(out.prices.l2).toBe("22"); // replaced leg is re-seeded from ITS price
  });

  it("re-seeds a leg whose quantity changed instead of keeping its old price", () => {
    const seeded = run({}, {});
    const moreQty = [ { ...legs[0], qty: 3, price: 44 }, legs[1] ];
    const out = run({ l1: "41.25", l2: "18" }, seeded.identities, moreQty);
    expect(out.prices.l1).toBe("44");
    expect(out.prices.l2).toBe("18");
  });
});

// The review panel is reused for both timings, so its displayed timing decides
// which limits, gate and confirm text it shows. It must read the intent frozen
// when the review opened — the mutable selector is not an input at all.
describe("reviewPanelTiming", () => {
  const CLOSED = { status: "closed" };

  it("projects the frozen intent and defaults an absent one to the regular review", () => {
    expect(reviewPanelTiming("amo")).toBe("amo");
    expect(reviewPanelTiming("regular")).toBe("regular");
    // Absent frozen intent: the resolver's own default, never a selector guess.
    for (const absent of [null, undefined, "", "AMO", "other"]) {
      expect(reviewPanelTiming(absent)).toBe("regular");
    }
  });

  it("cannot be turned into an AMO panel when the selector changes after a regular review opens", () => {
    // The user opens a regular review, then flips the builder selector to AMO.
    // Neither the panel nor the dispatch reads that later value, so both stay
    // regular: the panel must not show AMO limits while confirming executes.
    const frozen = "regular";
    expect(reviewPanelTiming(frozen)).toBe("regular");
    expect(resolveReviewedExecution({ reviewTiming: frozen, marketStatus: CLOSED }).action).toBe("regular");
  });

  it("cannot be turned into a regular panel when the selector changes after an AMO review opens", () => {
    const frozen = "amo";
    expect(reviewPanelTiming(frozen)).toBe("amo");
    expect(resolveReviewedExecution({ reviewTiming: frozen, marketStatus: CLOSED }).action).toBe("amo");
  });

  it("agrees with the dispatch resolver in every market state, and never converts an invalidated AMO review", () => {
    const states = [
      { marketStatus: CLOSED },
      { marketStatus: { status: "open" } },
      { marketStatus: { status: "unknown" } },
      { marketStatus: null },
      {},
      { marketStatus: CLOSED, marketStatusError: true },
    ];
    for (const frozen of ["amo", "regular", null]) {
      for (const state of states) {
        // The panel shows what was frozen; the resolver acts on that same value.
        expect(reviewPanelTiming(frozen) === "amo").toBe(frozen === "amo");
        const resolution = resolveReviewedExecution({ reviewTiming: frozen, ...state });
        // A frozen AMO review either queues an AMO or is refused (invalidated
        // when its market read can no longer be verified) — never regular. A
        // frozen regular review always stays on the regular path.
        if (frozen === "amo") {
          expect(["amo", "invalidated"]).toContain(resolution.action);
        } else {
          expect(resolution.action).toBe("regular");
        }
      }
    }
  });
});

// A queue attempt can lose its result after the backend committed the AMO.
describe("amoQueueErrorMessage", () => {
  const retryGuidance = (msg) => {
    expect(msg).toContain("same unchanged ticket");
    expect(msg).toContain("Scheduled AMO");
    expect(msg).toContain("new id");
  };

  it("reports an UNKNOWN outcome when the request never got a response", () => {
    // `lib/api.js` leaves `error.response` unset for a transport failure.
    const msg = amoQueueErrorMessage(new Error("Could not reach the server. Check your connection and try again."));
    expect(msg).toContain("outcome is unknown");
    expect(msg).toContain("may or may not have been queued");
    expect(msg).not.toContain("nothing was queued");
    retryGuidance(msg);
  });

  it("says a 5xx may already have queued the AMO, and that the client could not verify it", () => {
    const msg = amoQueueErrorMessage({ response: { status: 503, data: { detail: "upstream unavailable" } } });
    expect(msg).toContain("HTTP 503");
    expect(msg).toContain("may already be queued");
    expect(msg).toContain("could not verify");
    expect(msg).not.toContain("nothing was queued");
    retryGuidance(msg);
  });

  it("covers every 5xx, including the gateway errors that hide a committed AMO", () => {
    for (const status of [500, 502, 504]) {
      expect(amoQueueErrorMessage({ response: { status, data: {} } })).toContain(`HTTP ${status}`);
    }
  });

  it("preserves the backend's specific 4xx refusal instead of guessing", () => {
    const detail = "AMO_EXPIRATION_DATE_INVALID: Leg 1 has an invalid expiry. The AMO was not queued.";
    expect(amoQueueErrorMessage({ response: { status: 422, data: { detail } } })).toBe(detail);
    expect(amoQueueErrorMessage({ response: { status: 400, data: { detail: "AMO_LIMIT_NOT_MET: Leg 2 needs a limit price." } } }))
      .toBe("AMO_LIMIT_NOT_MET: Leg 2 needs a limit price.");
    // A known code still resolves through the shared human-readable defaults.
    expect(amoQueueErrorMessage({ response: { status: 409, data: { detail: "DUPLICATE_REQUEST: " } } }))
      .toBe("This request was already processed.");
  });

  it("leaves a 401 as a definitive refusal; the caller routes it to session expiry first", () => {
    expect(amoQueueErrorMessage({ response: { status: 401, data: { detail: "Session expired" } } }))
      .toBe("Session expired");
  });
});

// The backend stores every accepted expiry as `YYYY-MM-DD` (`_iso_or_none`),
// so the signature must be computed from that same canonical date: a retry
// spelled in another accepted form is the SAME ticket, not a second order.
describe("AMO signature expiry parity with the backend's date.fromisoformat", () => {
  const request = (expiry) =>
    buildAmoRequest({
      symbol: "NIFTY",
      strategy: { name: "Custom", id: null },
      legs: [
        { id: "l1", type: "call", strike: 24350, expiry, action: "buy", qty: 1 },
        { id: "l2", type: "call", strike: 24550, expiry, action: "sell", qty: 1 },
      ],
      lotSize: LOT,
      multiplier: 1,
      startingCapital: 500000,
      limitPrices: { l1: "40.5", l2: "18" },
    });
  const signatureFor = (expiry) => amoRequestSignature(request(expiry));

  it("keeps one identity for every spelling the backend canonicalizes", () => {
    // Each spelling was verified on the project's runtime (Python 3.12.3) to
    // parse to 2026-01-27 before this expectation was written.
    const canonical = signatureFor("2026-01-27");
    for (const equivalent of ["20260127", "2026-W05-2", "2026W052"]) {
      expect(signatureFor(equivalent)).toBe(canonical);
    }
    // A week-only ISO date is that week's Monday.
    expect(signatureFor("2026-W05")).toBe(signatureFor("2026-01-26"));
    expect(signatureFor("2026W05")).toBe(signatureFor("2026-01-26"));
  });

  it("reuses the client's key when a retry only re-spells the expiry", () => {
    const first = amoIdempotencyKey(null, request("2026-01-27"));
    const retry = amoIdempotencyKey(first, request("20260127"));
    expect(retry).toEqual(first);
    expect(retry.id).toBe(first.id);
  });

  it("matches Python's ISO week arithmetic around year boundaries", () => {
    // Verified with Python 3.12.3 on the project runtime.
    expect(signatureFor("2020-W53-1")).toBe(signatureFor("2020-12-28")); // 2020 has 53 ISO weeks
    expect(signatureFor("2025-W52-7")).toBe(signatureFor("2025-12-28"));
    expect(signatureFor("2026-W53-1")).toBe(signatureFor("2026-12-28")); // 2026 has 53 ISO weeks
    expect(signatureFor("2026-W01-1")).toBe(signatureFor("2025-12-29")); // week 1 of 2026 starts in 2025
    // 2025 only has 52 ISO weeks, so Python rejects week 53 of 2025.
    expect(signatureFor("2025-W53-1")).not.toBe(signatureFor("2025-12-29"));
  });

  it("keeps materially different dates distinct", () => {
    const base = signatureFor("2026-01-27");
    for (const other of ["2026-01-28", "2026-W05-3", "2026-W06", "2027-01-27", "2026-W06-1"]) {
      expect(signatureFor(other)).not.toBe(base);
    }
  });

  it("never normalizes a value the backend rejects, so it cannot share a real identity", () => {
    // Python 3.12.3 rejects every one of these; the queue answers 4xx, so the
    // raw string stays in the signature and can never collapse onto a real date.
    const rejected = [
      "2026-01-27T00:00:00",
      "2026-01-27 00:00:00",
      "20260127T000000",
      "2026-1-27",
      "2026-01-27Z",
      "2026-02-30",
      "20260230",
      "2026-13-01",
      "0000-01-01",
      "2026-W54-1",
      "2026-W05-8",
      "2025-001",
    ];
    const base = signatureFor("2026-01-27");
    const signatures = rejected.map(signatureFor);
    for (const signature of signatures) expect(signature).not.toBe(base);
    // Rejected values stay distinct from each other too.
    expect(new Set(signatures).size).toBe(rejected.length);
  });

  it("documents the invariant that the UI's own expiry source is already canonical", () => {
    // `buildAmoRequest` forwards `leg.expiry` untouched, and the builder only
    // produces `YYYY-MM-DD` (chain expiries from the backend and `addDays`), so
    // in the app only the canonical branch is exercised; the basic and week
    // forms exist purely to stay symmetric with the backend's parser.
    expect(request("2026-01-27").legs.map((l) => l.expiration_date)).toEqual([
      "2026-01-27",
      "2026-01-27",
    ]);
  });
});
