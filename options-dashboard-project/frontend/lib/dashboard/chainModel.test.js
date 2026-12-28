import { describe, it, expect } from "vitest";
import { buildDashboardModel, normalizeRow } from "./chainModel";
import { strikeGex, expiryGex, GEX_STATUS } from "@/lib/calculations/gex";

const SPOT = 104;

function fixtureChain() {
  return [
    {
      strike: 100,
      call: { ltp: 12, oi: 1000, chg_oi: 100, volume: 500, iv: 14, delta: 0.5, theta: -1, vega: 2, gamma: 0.01 },
      put: { ltp: 8, oi: 500, chg_oi: -50, volume: 300, iv: 16, delta: -0.5, theta: -1, vega: 2, gamma: 0.02 },
    },
    {
      strike: 110,
      call: { ltp: 5, oi: 200, chg_oi: null, volume: null, iv: null, delta: 0.3, theta: -1, vega: 1, gamma: 0.02 },
      put: { ltp: 4, oi: null, chg_oi: 20, volume: 100, iv: 18, delta: -0.3, theta: -1, vega: 1, gamma: null },
    },
    {
      strike: 120,
      call: { ltp: 2, oi: 300, chg_oi: -10, volume: 200, iv: 15, delta: 0.2, theta: -0.5, vega: 1, gamma: 0.005 },
      put: { ltp: 9, oi: 800, chg_oi: 30, volume: 400, iv: 17, delta: -0.2, theta: -0.5, vega: 1, gamma: 0.01 },
    },
  ];
}

function fixturePayload(overrides = {}) {
  return {
    symbol: "NIFTY",
    expiry_date: "2026-12-31",
    underlying_spot_price: SPOT,
    chain: fixtureChain(),
    ...overrides,
  };
}

describe("normalizeRow", () => {
  it("keeps valid values and maps missing leg fields to null (never zero)", () => {
    const model = buildDashboardModel(fixturePayload());
    const row = model.rows[1];
    expect(row.call.oi).toBe(200);
    expect(row.call.chg_oi).toBeNull();
    expect(row.call.volume).toBeNull();
    expect(row.call.iv).toBeNull();
    expect(row.put.oi).toBeNull();
    expect(row.put.gamma).toBeNull();
    expect(row.put.chg_oi).toBe(20);
    // Zero is a valid value, not missing.
    const zero = normalizeRow({ strike: 100, call: { oi: 0, chg_oi: 0 }, put: {} }, 100);
    expect(zero.call.oi).toBe(0);
    expect(zero.call.chg_oi).toBe(0);
    expect(zero.put.oi).toBeNull();
  });

  it("does not let NaN/Infinity strings escape as numbers", () => {
    const row = normalizeRow(
      { strike: 100, call: { oi: Number.NaN, volume: Number.POSITIVE_INFINITY, ltp: "bad" }, put: {} },
      100
    );
    expect(row.call.oi).toBeNull();
    expect(row.call.volume).toBeNull();
    expect(row.call.ltp).toBeNull();
  });
});

describe("buildDashboardModel", () => {
  it("normalizes identity and preserves fetched row order", () => {
    const model = buildDashboardModel(fixturePayload());
    expect(model.symbol).toBe("NIFTY");
    expect(model.expiryDate).toBe("2026-12-31");
    expect(model.spot).toBe(104);
    expect(model.strikeCount).toBe(3);
    expect(model.rows.map((r) => r.strike)).toEqual([100, 110, 120]);
    expect(model.atmStrike).toBe(100);
  });

  it("reuses canonical analytics for OI totals, PCR, and max pain when OI is complete", () => {
    const model = buildDashboardModel({
      symbol: "NIFTY",
      expiry_date: "2026-12-31",
      underlying_spot_price: SPOT,
      chain: [
        {
          strike: 100,
          call: { oi: 1000, gamma: 0.01 },
          put: { oi: 500, gamma: 0.02 },
        },
        {
          strike: 110,
          call: { oi: 200, gamma: 0.02 },
          put: { oi: 300, gamma: 0.01 },
        },
        {
          strike: 120,
          call: { oi: 300, gamma: 0.005 },
          put: { oi: 800, gamma: 0.01 },
        },
      ],
    });
    // call OI = 1000 + 200 + 300 = 1500; put OI = 500 + 300 + 800 = 1600
    expect(model.summary.totals).toEqual({ callOI: 1500, putOI: 1600 });
    expect(model.summary.pcr).toBeCloseTo(1600 / 1500);
    // Pain: s=100 -> 300*10 + 800*20 = 19000; s=110 -> 1000*10 + 800*10 = 18000;
    // s=120 -> 1000*20 + 200*10 = 22000.
    expect(model.summary.maxPain).toBe(110);
  });

  it("does not zero-fill partial OI in summary totals, PCR, or max pain", () => {
    // Fixture row 2 is missing put OI; call OI is complete.
    const model = buildDashboardModel(fixturePayload());
    expect(model.summary.totals).toEqual({ callOI: 1500, putOI: null });
    expect(model.summary.pcr).toBeNull();
    expect(model.summary.maxPain).toBeNull();
  });

  it("keeps genuine zero OI as complete input in summary totals", () => {
    const model = buildDashboardModel({
      symbol: "NIFTY",
      expiry_date: "2026-12-31",
      underlying_spot_price: 100,
      chain: [{ strike: 100, call: { oi: 0 }, put: { oi: 0 } }],
    });
    expect(model.summary.totals).toEqual({ callOI: 0, putOI: 0 });
    expect(model.summary.maxPain).toBe(100);
  });

  it("uses canonical strikeGex per row and expiryGex for the expiry summary", () => {
    const payload = fixturePayload();
    const model = buildDashboardModel(payload);
    const spot = payload.underlying_spot_price;

    const expectedStrike100 = strikeGex(payload.chain[0], spot);
    expect(model.rows[0].gex).toEqual(expectedStrike100);

    // Independently derived call/put GEX at spot 104 for strike 100:
    // call = 0.01 * 1000 * 104^2 * 0.01 = 1081.6
    // put  = -0.02 * 500 * 104^2 * 0.01 = -1081.6
    expect(model.rows[0].gex.callGex).toBeCloseTo(1081.6);
    expect(model.rows[0].gex.putGex).toBeCloseTo(-1081.6);
    expect(model.rows[0].gex.netGex).toBeCloseTo(0);
    expect(model.rows[0].gex.status).toBe(GEX_STATUS.AVAILABLE);

    // Middle strike: call side valid, put side gamma/OI missing -> partial.
    expect(model.rows[1].gex.status).toBe(GEX_STATUS.PARTIAL);
    expect(model.rows[1].gex.putGex).toBeNull();
    expect(model.rows[1].gex.netGex).toBeNull();

    const expiry = expiryGex(payload.chain, spot);
    expect(model.summary.gex).toEqual(expiry);
  });

  it("does not fabricate summary values when spot or legs are missing", () => {
    const model = buildDashboardModel({
      symbol: "NIFTY",
      expiry_date: "2026-12-31",
      underlying_spot_price: null,
      chain: [{ strike: 100, call: { oi: 10 }, put: {} }],
    });
    expect(model.spot).toBeNull();
    expect(model.atmStrike).toBeNull();
    expect(model.rows[0].gex.callGex).toBeNull();
    expect(model.rows[0].gex.netGex).toBeNull();
    expect(model.summary.gex.availabilityStatus).not.toBe(GEX_STATUS.AVAILABLE);
  });

  it("returns null totals/pcr/maxPain for an empty chain", () => {
    const model = buildDashboardModel({ symbol: "NIFTY", expiry_date: "2026-12-31", underlying_spot_price: 100, chain: [] });
    expect(model.rows).toEqual([]);
    expect(model.atmStrike).toBeNull();
    expect(model.summary.totals).toEqual({ callOI: null, putOI: null });
    expect(model.summary.pcr).toBeNull();
    expect(model.summary.maxPain).toBeNull();
    expect(model.summary.gex.availabilityStatus).toBe(GEX_STATUS.UNAVAILABLE);
  });

  it("handles missing payload input without throwing", () => {
    const model = buildDashboardModel(null);
    expect(model.symbol).toBeNull();
    expect(model.expiryDate).toBeNull();
    expect(model.rows).toEqual([]);
    expect(model.summary.totals).toEqual({ callOI: null, putOI: null });
    expect(model.summary.pcr).toBeNull();
    expect(model.summary.maxPain).toBeNull();
  });
});
