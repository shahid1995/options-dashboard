import { describe, it, expect } from "vitest";
import { topBy, totalKnown, strength } from "./rankings";

const rows = [
  { strike: 100, call: { oi: 500, volume: 100, chg_oi: 50 }, put: { oi: 200, volume: 300, chg_oi: -10 } },
  { strike: 110, call: { oi: 700, volume: null, chg_oi: -50 }, put: { oi: 100, volume: 200, chg_oi: 20 } },
  { strike: 120, call: { oi: 700, volume: 50, chg_oi: -5 }, put: { oi: 300, volume: 200, chg_oi: null } },
  { strike: 130, call: { oi: null, volume: 400, chg_oi: null }, put: { oi: null, volume: null, chg_oi: -30 } },
];

describe("topBy", () => {
  it("ranks call OI descending and excludes missing values", () => {
    const result = topBy(rows, "oi", "call");
    expect(result.items).toEqual([
      { strike: 110, value: 700 },
      { strike: 120, value: 700 },
      { strike: 100, value: 500 },
    ]);
    expect(result.total).toBe(1900);
  });

  it("breaks equal values by strike ascending", () => {
    const result = topBy(rows, "volume", "put");
    expect(result.items).toEqual([
      { strike: 100, value: 300 },
      { strike: 110, value: 200 },
      { strike: 120, value: 200 },
    ]);
  });

  it("ranks negative change in OI numerically (e.g. -5 above -50)", () => {
    const result = topBy(rows, "chg_oi", "call");
    expect(result.items).toEqual([
      { strike: 100, value: 50 },
      { strike: 120, value: -5 },
      { strike: 110, value: -50 },
    ]);
    expect(result.total).toBe(-5);
  });

  it("respects the limit", () => {
    const result = topBy(rows, "volume", "call", 2);
    expect(result.items).toEqual([
      { strike: 130, value: 400 },
      { strike: 100, value: 100 },
    ]);
    expect(result.total).toBe(500);
  });

  it("returns an empty ranking and null subtotal when the metric is all missing", () => {
    const result = topBy(
      [
        { strike: 100, call: { volume: null }, put: {} },
        { strike: 110, call: {}, put: {} },
      ],
      "volume",
      "call"
    );
    expect(result.items).toEqual([]);
    expect(result.total).toBeNull();
  });

  it("handles empty/undefined rows", () => {
    expect(topBy([], "oi", "call")).toEqual({ items: [], total: null });
    expect(topBy(undefined, "oi", "call")).toEqual({ items: [], total: null });
  });
});

describe("totalKnown", () => {
  it("sums finite numbers and ignores missing/invalid values", () => {
    expect(totalKnown([1, null, 2, undefined, Number.NaN, 4])).toBe(7);
  });

  it("returns null when no value is known", () => {
    expect(totalKnown([])).toBeNull();
    expect(totalKnown([null, undefined, Number.NaN])).toBeNull();
  });

  it("preserves a known zero", () => {
    expect(totalKnown([0])).toBe(0);
  });
});

describe("strength", () => {
  it("returns a numeric ratio of value to top value", () => {
    expect(strength(50, 100)).toBeCloseTo(0.5);
    expect(strength(-25, 100)).toBeCloseTo(-0.25);
  });

  it("clamps magnitude at 1", () => {
    expect(strength(150, 100)).toBe(1);
    expect(strength(-150, 100)).toBe(-1);
  });

  it("returns null when value or a positive top value is missing", () => {
    expect(strength(null, 100)).toBeNull();
    expect(strength(5, 0)).toBeNull();
    expect(strength(5, null)).toBeNull();
    expect(strength(Number.NaN, 100)).toBeNull();
  });
});
