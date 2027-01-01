import { describe, expect, it } from "vitest";
import {
  GREEK_CHANGE_COLUMNS,
  buildGreekChangeModel,
  liveAtm,
  openingAtm,
  strikeInRange,
  toIstDateString,
} from "../greekChange";
import workbookFixture from "./fixtures/workbookGreekBlock.json";

const CURRENT = "2026-12-28";
const NEXT = "2026-12-31";
const STRIKES = [24600, 24700, 24850, 25000, 25150, 25300, 25400];

function baseline(overrides = {}) {
  const contracts = [];
  for (const expiry of [CURRENT, NEXT]) {
    for (const strike of STRIKES) {
      for (const side of ["CE", "PE"]) {
        contracts.push({
          expiry, strike, side, status: "available", reason: null,
          delta: side === "CE" ? 0.5 : -0.8,
          theta: side === "CE" ? -1 : -1.5,
          vega: side === "CE" ? 4 : -2,
        });
      }
    }
  }
  return {
    status: "complete", reason: null, pair: { current_expiry: CURRENT, next_expiry: NEXT },
    trade_date: CURRENT, opening: { spot: 25000, atm: 25000 }, contracts, ...overrides,
  };
}

function chain(expiry) {
  return {
    expiry_date: expiry,
    underlying_spot_price: 25000,
    chain: STRIKES.map((strike) => ({
      strike,
      call: { delta: 0.6, theta: -2, vega: 10 },
      put: { delta: -1, theta: -2.5, vega: 8 },
    })),
  };
}

function model(
  b = baseline(),
  chains = { [CURRENT]: chain(CURRENT), [NEXT]: chain(NEXT) },
  liveSpot = 25000,
  extra = {}
) {
  return buildGreekChangeModel({ baseline: b, chains, liveSpot, today: CURRENT, ...extra });
}

describe("ATM and thresholds", () => {
  it("uses half-up 50 point rounding and the opening +0.001 anchor", () => {
    expect(liveAtm(25225)).toBe(25250);
    expect(openingAtm(25225)).toBe(25250);
    expect(liveAtm(25224.99)).toBe(25200);
    expect(openingAtm(25224.99)).toBe(25200);
  });

  it("uses inclusive live dynamic and opening static bounds", () => {
    expect(strikeInRange(24850, "CE", "delta", 25000, 25000)).toBe(true);
    expect(strikeInRange(25150, "PE", "theta", 25000, 25000)).toBe(true);
    expect(strikeInRange(24700, "CE", "svega", 25000, 25000)).toBe(true);
    expect(strikeInRange(25300, "PE", "svega", 25000, 25000)).toBe(true);
    expect(strikeInRange(24699, "CE", "svega", 25000, 25000)).toBe(false);
    expect(strikeInRange(24700, "CE", "delta", 25000, 25000)).toBe(false);
  });

  it("derives IST trade dates independent of the host timezone", () => {
    expect(toIstDateString("2026-12-28T18:29:59Z")).toBe("2026-12-28");
    expect(toIstDateString("2026-12-28T18:30:00Z")).toBe("2026-12-29");
    expect(toIstDateString("not-a-date")).toBeNull();
  });
});

describe("workbook equivalence fixtures", () => {
  it("matches Dashboard!B22:E25 and Dashboard!S22:V25 cached values for both expiries", () => {
    const result = buildGreekChangeModel({
      baseline: workbookFixture.baseline,
      chains: workbookFixture.chains,
      liveSpot: workbookFixture.live_spot,
      today: workbookFixture.today,
    });
    expect(result.status).toBe("available");
    expect(result.liveAtm).toBe(25300);
    expect(result.blocks).toHaveLength(2);

    const { "Dashboard!B23:E25": currentCells, "Dashboard!S23:V25": nextCells } =
      workbookFixture.sheet_cells;
    const rowKeys = ["call", "put", "diff"];

    for (const [block, expected] of [
      [result.blocks[0], currentCells],
      [result.blocks[1], nextCells],
    ]) {
      expect(block.available).toBe(true);
      expect(block.metrics.svega.call.available).toBe(true);
      for (let r = 0; r < rowKeys.length; r += 1) {
        for (let c = 0; c < GREEK_CHANGE_COLUMNS.length; c += 1) {
          const value = block.metrics[GREEK_CHANGE_COLUMNS[c]][rowKeys[r]];
          expect(value.available).toBe(true);
          expect(value.value).toBeCloseTo(expected[r][c], 6);
        }
      }
    }
  });

  it("matches the workbook precedents for dynamic ranges, static S Vega and delta asymmetry", () => {
    const result = buildGreekChangeModel({
      baseline: workbookFixture.baseline,
      chains: workbookFixture.chains,
      liveSpot: workbookFixture.live_spot,
      today: workbookFixture.today,
    });
    const current = result.blocks[0].metrics;
    const next = result.blocks[1].metrics;
    // Greeks (2)!N2/X2 and R2/AB2 precedents: current Put Delta is |live|-|open|.
    expect(current.delta.call.value).toBeCloseTo(1.09, 6);
    expect(current.delta.put.value).toBeCloseTo(-1.56, 6);
    // Greeks (2)!AS2/BC2 and AW2/BG2: next Put Delta is signed live-open.
    expect(next.delta.put.value).toBeCloseTo(1.39, 6);
    // Current and next S Vega remain opening-ATM +/-300 anchored.
    expect(current.svega.call.value).toBeCloseTo(-8.814, 6);
    expect(current.svega.put.value).toBeCloseTo(-29.652, 6);
    expect(next.svega.call.value).toBeCloseTo(0.829, 6);
    expect(next.svega.put.value).toBeCloseTo(-40.262, 6);
  });
});

describe("workbook aggregate conventions", () => {
  it("computes both expiries and keeps current ABS Put Delta versus next signed Put Delta", () => {
    const result = model();
    const current = result.blocks[0];
    const next = result.blocks[1];
    // Dynamic call/put sets each have 5 strikes. Static S Vega sets each have 6.
    expect(current.metrics.delta.call.value).toBeCloseTo(0.5);
    expect(current.metrics.delta.put.value).toBeCloseTo(1); // |−5| − |−4|
    expect(current.metrics.delta.diff.value).toBeCloseTo(-0.5);
    expect(next.metrics.delta.put.value).toBeCloseTo(-1); // signed −5 − (−4)
    expect(next.metrics.delta.diff.value).toBeCloseTo(1.5);
    expect(current.metrics.svega.call.value).toBeCloseTo(36); // 6 × (10−4)
    expect(current.metrics.svega.put.value).toBeCloseTo(60); // 6 × (8−(−2))
  });

  it("does not double-convert theta or vega and uses the one live spot for both", () => {
    const b = baseline();
    for (const c of b.contracts) if (c.expiry === NEXT) c.vega = 1;
    const result = model(b);
    // Opening 1 subtracted once from live 10, not multiplied by 0.01 again.
    expect(result.blocks[1].metrics.dvega.call.value).toBeCloseTo(45);
  });

  it("uses opening static thresholds even when live ATM moves", () => {
    const result = model(baseline(), { [CURRENT]: chain(CURRENT), [NEXT]: chain(NEXT) }, 24600);
    // Calls dynamic >=24450, puts <=24750; S Vega remains opening-ATM anchored.
    expect(result.liveAtm).toBe(24600);
    expect(result.blocks[0].metrics.svega.call.value).toBeCloseTo(36);
  });

  it("tracks inverse and repeated live ATM movement using one live spot for both blocks", () => {
    const chains = { [CURRENT]: chain(CURRENT), [NEXT]: chain(NEXT) };
    const up = model(baseline(), chains, 25400);
    expect(up.liveAtm).toBe(25400);
    // Calls >= 25250 -> strikes 25300 and 25400 (two strikes) for both blocks.
    expect(up.blocks[0].metrics.delta.call.value).toBeCloseTo(0.2);
    expect(up.blocks[1].metrics.delta.call.value).toBeCloseTo(0.2);

    const down = model(baseline(), chains, 24500);
    expect(down.liveAtm).toBe(24500);
    // Puts <= 24650 -> only strike 24600: current ABS |live|-|open| = 0.2,
    // next signed live-open = -0.2.
    expect(down.blocks[0].metrics.delta.put.value).toBeCloseTo(0.2);
    expect(down.blocks[1].metrics.delta.put.value).toBeCloseTo(-0.2);
  });
});

describe("availability", () => {
  it("distinguishes a valid zero from missing opening input", () => {
    const b = baseline();
    for (const c of b.contracts) {
      if (c.expiry === CURRENT && c.side === "PE") c.vega = 8; // live 8 − opening 8 = 0
    }
    expect(model(b).blocks[0].metrics.dvega.put).toMatchObject({ available: true, value: 0 });
    b.contracts.find((c) => c.expiry === CURRENT && c.strike === 25000 && c.side === "PE").status = "unavailable";
    const missing = model(b).blocks[0].metrics.dvega.put;
    expect(missing.available).toBe(false);
    expect(missing.value).toBeNull();
    expect(model(b).blocks[0].metrics.dvega.diff.available).toBe(false);
  });

  it("distinguishes a genuine live zero from a missing live contract", () => {
    const zeroChains = {
      [CURRENT]: chain(CURRENT),
      [NEXT]: chain(NEXT),
    };
    zeroChains[CURRENT].chain = zeroChains[CURRENT].chain.map((row) =>
      row.strike === 25000
        ? { ...row, call: { ...row.call, delta: 0 } }
        : row
    );
    const zero = model(baseline(), zeroChains);
    expect(zero.blocks[0].metrics.delta.call).toMatchObject({ available: true });

    const missingChain = {
      [CURRENT]: {
        ...chain(CURRENT),
        chain: chain(CURRENT).chain.filter((row) => row.strike !== 25000),
      },
      [NEXT]: chain(NEXT),
    };
    const missing = model(baseline(), missingChain);
    expect(missing.blocks[0].metrics.delta.call).toMatchObject({
      available: false,
      reason: "live_contract_missing",
    });
    expect(missing.blocks[0].metrics.delta.diff.available).toBe(false);
  });

  it("marks a live contract with no opening baseline as explicitly unavailable", () => {
    const b = baseline();
    b.contracts = b.contracts.filter(
      (c) => !(c.expiry === CURRENT && c.strike === 25000 && c.side === "CE")
    );
    const result = model(b);
    expect(result.blocks[0].metrics.delta.call).toMatchObject({
      available: false,
      reason: "opening_baseline_missing",
    });
    expect(result.blocks[1].metrics.delta.call.available).toBe(true);
  });

  it("marks a missing live Greek field unavailable rather than zero", () => {
    const chains = {
      [CURRENT]: {
        ...chain(CURRENT),
        chain: chain(CURRENT).chain.map((row) =>
          row.strike === 25000
            ? { ...row, call: { ...row.call, delta: null } }
            : row
        ),
      },
      [NEXT]: chain(NEXT),
    };
    expect(model(baseline(), chains).blocks[0].metrics.delta.call).toMatchObject({
      available: false,
      reason: "live_greek_unavailable",
    });
  });

  it("marks dynamic metrics unavailable without a live spot but can compute S Vega", () => {
    const noSpot = (expiry) => ({ ...chain(expiry), underlying_spot_price: null });
    const result = model(baseline(), { [CURRENT]: noSpot(CURRENT), [NEXT]: noSpot(NEXT) }, null);
    expect(result.liveSpot).toBeNull();
    expect(result.blocks[0].metrics.delta.call).toMatchObject({ available: false, reason: "no_contracts_in_range" });
    expect(result.blocks[0].metrics.svega.call.available).toBe(true);
  });

  it("falls back to the current-pair feed spot, then the next-pair feed spot", () => {
    const result = model(baseline(), { [CURRENT]: chain(CURRENT), [NEXT]: chain(NEXT) }, null);
    expect(result.liveSpot).toBe(25000);
    expect(result.blocks[0].metrics.delta.call.available).toBe(true);

    const nextOnly = {
      [CURRENT]: { ...chain(CURRENT), underlying_spot_price: null },
      [NEXT]: chain(NEXT),
    };
    const fallback = model(baseline(), nextOnly, null);
    expect(fallback.liveSpot).toBe(25000);
    expect(fallback.blocks[0].metrics.delta.call.available).toBe(true);
  });

  it("never joins a feed carrying another expiry", () => {
    const result = model(baseline(), { [CURRENT]: chain(NEXT), [NEXT]: chain(CURRENT) });
    expect(result.blocks[0].available).toBe(false);
    expect(result.blocks[0].metrics.delta.call.reason).toBe("live_chain_expiry_mismatch");
  });

  it("rejects cross-day opening baselines and missing trade dates", () => {
    const stale = model(baseline({ trade_date: "2026-12-27" }));
    expect(stale.status).toBe("unavailable");
    expect(stale.reason).toBe("stale_opening_trade_date");
    expect(stale.stale).toBe(true);

    const undated = model(baseline({ trade_date: null }));
    expect(undated.status).toBe("unavailable");
    expect(undated.reason).toBe("opening_trade_date_unavailable");
  });

  it("marks stale live chains unavailable instead of mixing them with today's opening", () => {
    const staleWrapper = {
      chain: chain(CURRENT),
      lastUpdated: new Date("2026-12-27T04:00:00Z"),
      error: null,
      mode: "live",
    };
    const result = model(
      baseline(),
      { [CURRENT]: staleWrapper, [NEXT]: { ...staleWrapper, chain: chain(NEXT) } },
      25000
    );
    expect(result.status).toBe("stale");
    expect(result.stale).toBe(true);
    expect(result.blocks[0].stale).toBe(true);
    expect(result.blocks[0].available).toBe(false);
    expect(result.blocks[0].metrics.delta.call.reason).toBe("stale_live_data");
  });

  it("keeps dynamic metrics unavailable while an extension is pending or failed, but keeps S Vega", () => {
    const chains = { [CURRENT]: chain(CURRENT), [NEXT]: chain(NEXT) };
    const pending = model(baseline(), chains, 25400, {
      extension: { required: true, covered: false, loading: true, error: null },
    });
    expect(pending.blocks[0].metrics.delta.call).toMatchObject({
      available: false,
      reason: "dynamic_extension_pending",
    });
    expect(pending.blocks[0].metrics.svega.call.available).toBe(true);

    const failed = model(baseline(), chains, 25400, {
      extension: { required: true, covered: false, loading: false, error: "failed" },
    });
    expect(failed.blocks[0].metrics.delta.call).toMatchObject({
      available: false,
      reason: "dynamic_extension_failed",
    });
    expect(failed.blocks[0].metrics.svega.call.available).toBe(true);

    const covered = model(baseline(), chains, 25400, {
      extension: { required: true, covered: true, loading: false, error: null },
    });
    expect(covered.blocks[0].metrics.delta.call.available).toBe(true);
  });
});

describe("feed wrapper payloads", () => {
  it("accepts the useChainFeed wrapper shape and reads expiry from the chain payload", () => {
    const wrapper = {
      chain: chain(CURRENT),
      lastUpdated: new Date("2026-12-28T04:00:00Z"),
      error: null,
      mode: "live",
    };
    const result = buildGreekChangeModel({
      baseline: baseline(),
      chains: { [CURRENT]: wrapper, [NEXT]: { ...wrapper, chain: chain(NEXT) } },
      liveSpot: null,
      today: CURRENT,
    });
    expect(result.status).toBe("available");
    expect(result.blocks[0].available).toBe(true);
    expect(result.blocks[0].asOf).toEqual(wrapper.lastUpdated);
    expect(result.blocks[0].mode).toBe("live");
    expect(result.liveSpot).toBe(25000);
  });

  it("surfaces feed errors on the affected block", () => {
    const wrapper = {
      chain: chain(CURRENT),
      lastUpdated: new Date("2026-12-28T04:00:00Z"),
      error: "websocket closed",
      mode: "polling",
    };
    const result = buildGreekChangeModel({
      baseline: baseline(),
      chains: { [CURRENT]: wrapper, [NEXT]: { ...wrapper, chain: chain(NEXT) } },
      liveSpot: 25000,
      today: CURRENT,
    });
    expect(result.blocks[0].feedError).toBe("websocket closed");
    expect(result.blocks[0].mode).toBe("polling");
  });
});
