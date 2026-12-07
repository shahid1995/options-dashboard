import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";

// `fmtIst` labels the AMO review/session times. Its output must not depend on
// the runtime's locale hour-cycle preference, so the option is pinned at the
// source level like the rest of this page's wiring (the page is a client
// component with hooks and fetches, so it has no DOM harness).
const source = readFileSync(new URL("./page.js", import.meta.url), "utf8");

function region(startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  expect(start, `missing ${startMarker}`).toBeGreaterThan(-1);
  const end = source.indexOf(endMarker, start);
  expect(end, `missing ${endMarker}`).toBeGreaterThan(start);
  return source.slice(start, end);
}

describe("fmtIst pins a deterministic 24-hour IST format", () => {
  const fmtIst = region("function fmtIst(iso) {", "/* ----------");

  it("formats in IST", () => {
    expect(fmtIst).toContain('timeZone: "Asia/Kolkata"');
  });

  it("pins hour12 instead of inheriting the locale default", () => {
    expect(fmtIst).toMatch(/hour12:\s*false/);
    expect(fmtIst).not.toMatch(/hour12:\s*true/);
  });

  it("keeps the date/time components it always displayed", () => {
    for (const option of ['day: "2-digit"', 'month: "short"', 'hour: "2-digit"', 'minute: "2-digit"']) {
      expect(fmtIst).toContain(option);
    }
    // The unparseable/empty fallback is unchanged.
    expect(fmtIst).toContain('return "—";');
  });
});
