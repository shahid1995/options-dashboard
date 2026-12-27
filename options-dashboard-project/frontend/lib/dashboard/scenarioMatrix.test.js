import { describe, it, expect } from "vitest";
import {
  MATRIX_COLUMNS,
  MATRIX_ROW_DEFS,
  MATRIX_UNAVAILABLE_MESSAGE,
  buildScenarioMatrixModel,
  formatMatrixAsOf,
  normalizeScenarioCount,
} from "./scenarioMatrix";

const payload = {
  status: "ok",
  reason: null,
  message: null,
  symbol: "NIFTY",
  expiry_date: "2026-12-29",
  interval: "3min",
  as_of: "2026-12-24T11:33:00+05:30",
  universe: {
    atm_strike: 25350,
    ce_strikes: [25350, 25400, 25450, 25500, 25550],
    pe_strikes: [25350, 25300, 25250, 25200, 25150],
    reference_spot: 25342.85,
  },
  columns: MATRIX_COLUMNS.map((c) => ({ ...c })),
  rows: [
    {
      key: "reference",
      label: "ignored backend label",
      as_of: "2026-12-24T11:33:00+05:30",
      values: {
        vix_down_ce_down: 15,
        vix_up_ce_up: 1,
        vix_down_pe_up: 13,
        vix_up_pe_down: 0,
        pe_down_minus_ce_down: -15,
        ce_up_minus_pe_up: -12,
      },
    },
    {
      key: "previous",
      label: "ignored backend label",
      as_of: "2026-12-24T11:30:00+05:30",
      values: {
        vix_down_ce_down: 3,
        vix_up_ce_up: 2,
        vix_down_pe_up: 1,
        vix_up_pe_down: 0,
        pe_down_minus_ce_down: -3,
        ce_up_minus_pe_up: 1,
      },
    },
  ],
};

describe("buildScenarioMatrixModel", () => {
  it("maps the approved payload into two fixed rows and six fixed columns in contract order", () => {
    const model = buildScenarioMatrixModel(payload);
    expect(model.available).toBe(true);
    expect(model.status).toBe("ok");
    expect(model.symbol).toBe("NIFTY");
    expect(model.expiryDate).toBe("2026-12-29");
    expect(model.interval).toBe("3min");
    expect(model.asOf).toBe("2026-12-24T11:33:00+05:30");
    expect(model.columns.map((c) => c.key)).toEqual([
      "vix_down_ce_down",
      "vix_up_ce_up",
      "vix_down_pe_up",
      "vix_up_pe_down",
      "pe_down_minus_ce_down",
      "ce_up_minus_pe_up",
    ]);
    expect(model.columns.map((c) => c.label)).toEqual([
      "VIX down / CE down",
      "VIX up / CE up",
      "VIX down / PE up",
      "VIX up / PE down",
      "PE down \u2212 CE down",
      "CE up \u2212 PE up",
    ]);
    // Fixed contract order regardless of payload row order/labels.
    expect(model.rows.map((r) => r.key)).toEqual(["previous", "reference"]);
    expect(model.rows.map((r) => r.label)).toEqual(MATRIX_ROW_DEFS.map((r) => r.label));
    expect(model.rows[0].asOf).toBe("2026-12-24T11:30:00+05:30");
    expect(model.rows[1].asOf).toBe("2026-12-24T11:33:00+05:30");
    expect(model.universe.atmStrike).toBe(25350);
    expect(model.universe.referenceSpot).toBe(25342.85);
  });

  it("preserves negative differences and zero counts", () => {
    const model = buildScenarioMatrixModel(payload);
    expect(model.rows[0].values.pe_down_minus_ce_down).toBe(-3);
    expect(model.rows[1].values.pe_down_minus_ce_down).toBe(-15);
    expect(model.rows[1].values.ce_up_minus_pe_up).toBe(-12);
    expect(model.rows[1].values.vix_up_pe_down).toBe(0);
  });

  it("turns missing and invalid values into null without zero-filling", () => {
    const model = buildScenarioMatrixModel({
      ...payload,
      rows: [
        {
          key: "previous",
          as_of: "2026-12-24T11:30:00+05:30",
          values: {
            vix_down_ce_down: null,
            vix_up_ce_up: "NaN",
            vix_down_pe_up: undefined,
            vix_up_pe_down: 1.5,
            pe_down_minus_ce_down: true,
            // ce_up_minus_pe_up omitted
          },
        },
        {
          key: "reference",
          as_of: null,
          values: {},
        },
      ],
    });
    expect(model.available).toBe(true);
    for (const row of model.rows) {
      for (const column of MATRIX_COLUMNS) {
        expect(row.values[column.key]).toBeNull();
      }
    }
    expect(model.rows[1].asOf).toBeNull();
  });

  it("accepts numeric strings that are finite integers and rejects non-integers", () => {
    expect(normalizeScenarioCount("13")).toBe(13);
    expect(normalizeScenarioCount("-12")).toBe(-12);
    expect(normalizeScenarioCount(0)).toBe(0);
    expect(normalizeScenarioCount(2.5)).toBeNull();
    expect(normalizeScenarioCount("")).toBeNull();
    expect(normalizeScenarioCount(false)).toBeNull();
    expect(normalizeScenarioCount(Infinity)).toBeNull();
  });

  it("returns an explicit unavailable model for an unavailable payload", () => {
    const model = buildScenarioMatrixModel({
      status: "unavailable",
      reason: "insufficient_history",
      message: "Not enough aligned 3-minute history.",
      symbol: "NIFTY",
      expiry_date: "2026-12-29",
      interval: "3min",
      as_of: null,
      universe: null,
      columns: MATRIX_COLUMNS,
      rows: [],
    });
    expect(model.available).toBe(false);
    expect(model.status).toBe("unavailable");
    expect(model.reason).toBe("insufficient_history");
    expect(model.message).toBe("Not enough aligned 3-minute history.");
    expect(model.rows).toEqual([]);
    expect(model.asOf).toBeNull();
    expect(model.columns).toHaveLength(6);
  });

  it("returns unavailable with no invented rows for null, empty, or malformed payloads", () => {
    for (const input of [null, undefined, {}, [], "nope"]) {
      const model = buildScenarioMatrixModel(input);
      expect(model.available).toBe(false);
      expect(model.status).toBe("unavailable");
      expect(model.rows).toEqual([]);
      expect(model.message).toBe(MATRIX_UNAVAILABLE_MESSAGE);
      expect(JSON.stringify(model)).not.toContain("15");
      expect(JSON.stringify(model)).not.toContain("13");
    }
  });

  it("treats an ok status with a missing row as unavailable", () => {
    const model = buildScenarioMatrixModel({
      ...payload,
      rows: [payload.rows[1]],
    });
    expect(model.available).toBe(false);
    expect(model.status).toBe("unavailable");
    expect(model.rows).toEqual([]);
  });

  it("ignores unknown columns rather than adding them to the approved six", () => {
    const model = buildScenarioMatrixModel({
      ...payload,
      rows: payload.rows.map((row) => ({
        ...row,
        values: { ...row.values, extra_count: 99 },
      })),
    });
    expect(model.columns).toHaveLength(6);
    expect(model.rows[1].values.extra_count).toBeUndefined();
  });
});

describe("formatMatrixAsOf", () => {
  it("formats offset timestamps explicitly in IST", () => {
    expect(formatMatrixAsOf("2026-12-24T11:33:00+05:30")).toBe(
      "24 Dec 2026, 11:33 IST"
    );
    expect(formatMatrixAsOf("2026-12-24T06:03:00Z")).toBe(
      "24 Dec 2026, 11:33 IST"
    );
  });

  it("renders an em dash for missing or invalid timestamps", () => {
    expect(formatMatrixAsOf(null)).toBe("—");
    expect(formatMatrixAsOf("")).toBe("—");
    expect(formatMatrixAsOf("not-a-date")).toBe("—");
  });
});
