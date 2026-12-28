import { describe, it, expect } from "vitest";
import { DASH, toFiniteNumber, fmtNum, fmtSigned, fmtDecimal, fmtRatio } from "./format";

describe("dashboard format helpers", () => {
  it("rejects missing, whitespace-only and non-finite inputs", () => {
    for (const value of [
      null,
      undefined,
      "",
      " ",
      "   ",
      "\t\n",
      true,
      false,
      NaN,
      Infinity,
      -Infinity,
      "NaN",
      "Infinity",
      "not-a-number",
      {},
      [],
    ]) {
      expect(toFiniteNumber(value)).toBeNull();
    }
  });

  it("parses finite zero, positive, negative and padded numeric strings", () => {
    expect(toFiniteNumber(0)).toBe(0);
    expect(toFiniteNumber("0")).toBe(0);
    expect(toFiniteNumber(42)).toBe(42);
    expect(toFiniteNumber(" 12.5 ")).toBe(12.5);
    expect(toFiniteNumber(-7.25)).toBe(-7.25);
    expect(toFiniteNumber("-7.25")).toBe(-7.25);
  });

  it("renders em dashes for whitespace-only strings in every formatter", () => {
    for (const value of ["", " ", "\t", "\n  "]) {
      expect(fmtNum(value)).toBe(DASH);
      expect(fmtSigned(value)).toBe(DASH);
      expect(fmtDecimal(value)).toBe(DASH);
      expect(fmtRatio(value)).toBe(DASH);
    }
  });

  it("renders em dashes for null, undefined, booleans and non-finite values", () => {
    for (const value of [null, undefined, true, false, NaN, Infinity, -Infinity]) {
      expect(fmtNum(value)).toBe(DASH);
      expect(fmtSigned(value)).toBe(DASH);
      expect(fmtDecimal(value)).toBe(DASH);
      expect(fmtRatio(value)).toBe(DASH);
    }
  });

  it("formats zero, positive and negative numbers without turning them into dashes", () => {
    expect(fmtNum(0)).toBe("0");
    expect(fmtNum(42)).toBe("42");
    expect(fmtNum(-7)).toBe("-7");
    expect(fmtSigned(0)).toBe("0");
    expect(fmtSigned(5)).toBe("+5");
    expect(fmtSigned(-5)).toBe("-5");
    expect(fmtDecimal(0)).toBe("0");
    expect(fmtDecimal(3.5)).toBe("3.5");
    expect(fmtDecimal(-2.25)).toBe("-2.25");
    expect(fmtRatio(0)).toBe("0.00");
    expect(fmtRatio(1.5)).toBe("1.50");
    expect(fmtRatio(-0.5)).toBe("-0.50");
  });
});
