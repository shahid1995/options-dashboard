// =============================================================================
// StrikeNova Design Tokens — WCAG contrast regression tests
// =============================================================================
// Computes the WCAG 2.x relative-luminance contrast ratio from the live token
// values (no hard-coded expected ratios) so a token edit cannot silently drop
// readable text or semantic accents below AA on any dark surface.
import { describe, it, expect } from "vitest";
import { COLOR } from "./tokens";

const SURFACE_KEYS = ["base", "baseElevated", "surfaceDeep", "surface", "surfaceElevated"];

// Text-level tokens that are rendered as normal-size copy, labels or numbers.
const TEXT_LEVEL_TOKENS = [
  "textPrimary",
  "textSecondary",
  "textMuted",
  "textFaint",
  "strategy",
  "positive",
  "negative",
  "info",
  "intelligence",
  "warning",
];

function hexToRgb(hex) {
  const h = hex.replace("#", "");
  return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16) / 255);
}

function relativeLuminance(hex) {
  const [r, g, b] = hexToRgb(hex).map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrastRatio(foreground, background) {
  const a = relativeLuminance(foreground);
  const b = relativeLuminance(background);
  const [hi, lo] = a >= b ? [a, b] : [b, a];
  return (hi + 0.05) / (lo + 0.05);
}

describe("COLOR — WCAG AA contrast on dark surfaces", () => {
  for (const token of TEXT_LEVEL_TOKENS) {
    it(`${token} clears 4.5:1 on every dark surface`, () => {
      expect(COLOR[token]).toMatch(/^#[0-9A-Fa-f]{6}$/);
      for (const surfaceKey of SURFACE_KEYS) {
        const ratio = contrastRatio(COLOR[token], COLOR[surfaceKey]);
        expect(
          ratio,
          `${token} ${COLOR[token]} on ${surfaceKey} ${COLOR[surfaceKey]} = ${ratio.toFixed(2)}:1`
        ).toBeGreaterThanOrEqual(4.5);
      }
    });
  }

  it("keeps semantic accent hues distinct (negative is red, positive green, warning amber)", () => {
    const [nr, ng, nb] = hexToRgb(COLOR.negative);
    expect(nr).toBeGreaterThan(ng);
    expect(nr).toBeGreaterThan(nb);

    const [pr, pg, pb] = hexToRgb(COLOR.positive);
    expect(pg).toBeGreaterThan(pr);
    expect(pg).toBeGreaterThan(pb);

    const [wr, wg, wb] = hexToRgb(COLOR.warning);
    expect(wr).toBeGreaterThan(wg);
    expect(wg).toBeGreaterThan(wb);
  });

  it("defines negativeDim from the same red channel family as negative", () => {
    const [r, g, b] = hexToRgb(COLOR.negative).map((c) => Math.round(c * 255));
    expect(COLOR.negativeDim).toBe(`rgba(${r}, ${g}, ${b}, 0.15)`);
  });
});
