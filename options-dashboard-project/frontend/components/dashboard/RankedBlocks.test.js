import { describe, it, expect } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import RankedBlocks from "./RankedBlocks";
import { buildDashboardModel } from "@/lib/dashboard/chainModel";

const payload = {
  symbol: "NIFTY",
  expiry_date: "2026-12-31",
  underlying_spot_price: 104,
  chain: [
    { strike: 100, call: { oi: 500, volume: 100, chg_oi: 50 }, put: { oi: 200, volume: 300, chg_oi: -10 } },
    { strike: 110, call: { oi: 700, volume: null, chg_oi: -50 }, put: { oi: 100, volume: 200, chg_oi: 20 } },
    { strike: 120, call: { oi: 700, volume: 50, chg_oi: -5 }, put: { oi: 300, volume: 200, chg_oi: null } },
    { strike: 130, call: { oi: null, volume: 400, chg_oi: null }, put: { oi: null, volume: null, chg_oi: -30 } },
  ],
};

const model = buildDashboardModel(payload);

function render(node) {
  return renderToStaticMarkup(node);
}

describe("RankedBlocks", () => {
  it("renders Open Interest, Volume, and Change in OI blocks with Call and Put", () => {
    const html = render(<RankedBlocks model={model} />);
    expect(html).toContain("Open Interest");
    expect(html).toContain("Volume");
    expect(html).toContain("Change in OI");
    expect(html).toContain("Call");
    expect(html).toContain("Put");
    // Totals for the ranked items.
    expect(html).toContain("Total: 1,900"); // call OI: 700 + 700 + 500
    expect(html).toContain("Total: 600"); // put OI: 300 + 200 + 100
    expect(html).toContain("Total: 550"); // call volume: 400 + 100 + 50
    expect(html).toContain("Total: 700"); // put volume: 300 + 200 + 200
    expect(html).toContain("+50");
    expect(html).toContain("Total: -5"); // call chg_oi: 50 + -5 + -50
    expect(html).toContain("Total: -20"); // put chg_oi: 20 + -10 + -30
  });

  it("limits each side to the top 5 rows", () => {
    const rows = Array.from({ length: 9 }, (_, i) => ({
      strike: 100 + i * 10,
      call: { volume: (i + 1) * 100, oi: 0, chg_oi: 0 },
      put: { volume: 0, oi: 0, chg_oi: 0 },
    }));
    const m = buildDashboardModel({ symbol: "NIFTY", expiry_date: "2026-12-31", underlying_spot_price: 100, chain: rows });
    const html = render(<RankedBlocks model={m} />);
    // Highest call volumes: 900, 800, 700, 600, 500; 400 should be excluded.
    expect(html).toContain(">900<");
    expect(html).toContain(">500<");
    expect(html).not.toContain(">400<");
  });

  it("renders cleanly for fewer than 5 rows and all-missing metrics", () => {
    const m = buildDashboardModel({
      symbol: "NIFTY",
      expiry_date: "2026-12-31",
      underlying_spot_price: 100,
      chain: [{ strike: 100, call: {}, put: {} }],
    });
    const html = render(<RankedBlocks model={m} />);
    expect(html).toContain("No data");
    expect(html).toContain("—");
    expect(html).not.toContain("NaN");
    expect(html).not.toContain("undefined");
  });

  it("does not render gated signal labels", () => {
    const html = render(<RankedBlocks model={model} />);
    expect(html).not.toMatch(/WTT|WTB|RSt|SSt/);
  });
});
