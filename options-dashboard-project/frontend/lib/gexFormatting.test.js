import { describe, expect, it } from "vitest";
import { fmtGex } from "./gexFormatting";

describe("fmtGex", () => {
  describe("missing and invalid values", () => {
    it("returns an em dash for null", () => {
      expect(fmtGex(null)).toBe("—");
    });

    it("returns an em dash for undefined", () => {
      expect(fmtGex(undefined)).toBe("—");
    });

    it("returns an em dash for NaN", () => {
      expect(fmtGex(NaN)).toBe("—");
    });

    it("returns an em dash for positive infinity", () => {
      expect(fmtGex(Infinity)).toBe("—");
    });

    it("returns an em dash for negative infinity", () => {
      expect(fmtGex(-Infinity)).toBe("—");
    });
  });

  describe("signs and small values", () => {
    it("keeps the positive sign for positive zero", () => {
      expect(fmtGex(0)).toBe("+₹0");
    });

    it("keeps the zero convention for negative zero", () => {
      expect(fmtGex(-0)).toBe("+₹0");
    });

    it("formats small positive values", () => {
      expect(fmtGex(0.4)).toBe("+₹0");
      expect(fmtGex(12.4)).toBe("+₹12");
    });

    it("formats small negative values", () => {
      expect(fmtGex(-12.4)).toBe("−₹12");
    });

    it("does not display a negative sign when a negative value rounds to zero", () => {
      expect(fmtGex(-0.4)).toBe("+₹0");
      expect(fmtGex(-0.49)).toBe("+₹0");
    });

    it("formats values that round to one rupee", () => {
      expect(fmtGex(0.5)).toBe("+₹1");
      expect(fmtGex(0.6)).toBe("+₹1");
      expect(fmtGex(-0.5)).toBe("−₹1");
      expect(fmtGex(-0.6)).toBe("−₹1");
    });
  });

  describe("lakh boundaries", () => {
    it("keeps values below the rounded lakh threshold in rupees", () => {
      expect(fmtGex(99_999)).toBe("+₹99,999");
      expect(fmtGex(99_999.4)).toBe("+₹99,999");
      expect(fmtGex(-99_999.4)).toBe("−₹99,999");
    });

    it("promotes values that round to exactly ₹1 lakh", () => {
      expect(fmtGex(99_999.5)).toBe("+₹1.00 L");
      expect(fmtGex(99_999.6)).toBe("+₹1.00 L");
      expect(fmtGex(-99_999.6)).toBe("−₹1.00 L");
    });

    it("formats exactly ₹1 lakh in lakh notation", () => {
      expect(fmtGex(100_000)).toBe("+₹1.00 L");
      expect(fmtGex(-100_000)).toBe("−₹1.00 L");
    });
  });

  describe("crore boundaries", () => {
    it("keeps values below the 100.00 L rounding boundary in lakh", () => {
      expect(fmtGex(9_949_000)).toBe("+₹99.49 L");
      expect(fmtGex(9_949_999)).toBe("+₹99.50 L");
      expect(fmtGex(9_950_000)).toBe("+₹99.50 L");
      expect(fmtGex(9_999_499)).toBe("+₹99.99 L");
      expect(fmtGex(-9_949_999)).toBe("−₹99.50 L");
      expect(fmtGex(-9_950_000)).toBe("−₹99.50 L");
      expect(fmtGex(-9_999_499)).toBe("−₹99.99 L");
    });

    it("promotes at ₹9,999,500 where lakh rounds to 100.00 L", () => {
      expect(fmtGex(9_999_500)).toBe("+₹1.00 Cr");
      expect(fmtGex(-9_999_500)).toBe("−₹1.00 Cr");
    });

    it("formats exactly ₹1 crore in crore notation", () => {
      expect(fmtGex(10_000_000)).toBe("+₹1.00 Cr");
      expect(fmtGex(-10_000_000)).toBe("−₹1.00 Cr");
    });

    it("matches the exact boundary policy table", () => {
      expect(fmtGex(9_949_999)).toBe("+₹99.50 L");
      expect(fmtGex(9_950_000)).toBe("+₹99.50 L");
      expect(fmtGex(9_999_499)).toBe("+₹99.99 L");
      expect(fmtGex(9_999_500)).toBe("+₹1.00 Cr");
      expect(fmtGex(10_000_000)).toBe("+₹1.00 Cr");
    });
  });

  describe("ordinary values", () => {
    it("formats positive and negative amounts in rupees", () => {
      expect(fmtGex(1_234)).toBe("+₹1,234");
      expect(fmtGex(-1_234)).toBe("−₹1,234");
    });

    it("formats positive and negative lakh values", () => {
      expect(fmtGex(250_000)).toBe("+₹2.50 L");
      expect(fmtGex(-250_000)).toBe("−₹2.50 L");
    });

    it("formats positive and negative crore values", () => {
      expect(fmtGex(25_000_000)).toBe("+₹2.50 Cr");
      expect(fmtGex(-25_000_000)).toBe("−₹2.50 Cr");
    });

    it("preserves original two-decimal rounding for midpoint values", () => {
      expect(fmtGex(100_500)).toBe("+₹1.00 L");
      expect(fmtGex(-100_500)).toBe("−₹1.00 L");
      expect(fmtGex(10_050_000)).toBe("+₹1.00 Cr");
      expect(fmtGex(-10_050_000)).toBe("−₹1.00 Cr");
    });

    it("preserves Indian digit grouping and two-decimal unit precision", () => {
      expect(fmtGex(12_345)).toBe("+₹12,345");
      expect(fmtGex(1_234_567)).toBe("+₹12.35 L");
      expect(fmtGex(123_456_789)).toBe("+₹12.35 Cr");
    });
  });
});
