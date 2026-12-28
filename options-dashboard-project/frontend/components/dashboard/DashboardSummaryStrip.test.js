import { describe, it, expect } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import DashboardSummaryStrip from "./DashboardSummaryStrip";
import { buildDashboardModel } from "@/lib/dashboard/chainModel";

const payload = {
  symbol: "NIFTY",
  expiry_date: "2026-12-31",
  underlying_spot_price: 104,
  chain: [
    {
      strike: 100,
      call: { oi: 1000, gamma: 0.01 },
      put: { oi: 500, gamma: 0.02 },
    },
    {
      strike: 110,
      call: { oi: 200, gamma: 0.02 },
      put: { oi: null, gamma: null },
    },
  ],
};

function render(node) {
  return renderToStaticMarkup(node);
}

describe("DashboardSummaryStrip", () => {
  it("renders all summary metrics and identity", () => {
    const model = buildDashboardModel(payload);
    const html = render(
      <DashboardSummaryStrip model={model} lastUpdated={new Date("2026-12-27T09:45:00Z")} />
    );
    expect(html).toContain("Dashboard summary");
    expect(html).toContain("NIFTY");
    expect(html).toContain("2026-12-31");
    expect(html).toContain("SPOT");
    expect(html).toContain("104.00");
    expect(html).toContain("CALL OI");
    expect(html).toMatch(/CALL OI<\/div><div[^>]*>1,200<\/div>/);
    // Row 2 put OI is missing, so the put side is incomplete and must render
    // as an em dash rather than a zero-filled subtotal.
    expect(html).toContain("PUT OI");
    expect(html).toMatch(/PUT OI<\/div><div[^>]*>\u2014<\/div>/);
    expect(html).not.toContain(">500<");
    expect(html).toContain("PCR (OI)");
    expect(html).toMatch(/PCR \(OI\)<\/div><div[^>]*>\u2014<\/div>/);
    expect(html).toContain("MAX PAIN");
    expect(html).toMatch(/MAX PAIN<\/div><div[^>]*>\u2014<\/div>/);
    expect(html).toContain("NET GEX");
    expect(html).toContain("Updated");
    expect(html).not.toContain("NaN");
    expect(html).not.toContain("undefined");
  });

  it("renders em dashes for missing values and does not invent a timestamp", () => {
    const html = render(<DashboardSummaryStrip model={null} lastUpdated={null} />);
    expect(html).toContain("—");
    expect(html).toContain("Expiry —");
    expect(html).toContain("Updated —");
    expect(html).not.toContain("NaN");
    expect(html).not.toContain("undefined");
    expect(html).not.toContain("Invalid Date");
  });

  it("keeps large values finite and readable", () => {
    const model = buildDashboardModel({
      symbol: "NIFTY",
      expiry_date: "2026-12-31",
      underlying_spot_price: 25342.85,
      chain: [
        {
          strike: 25350,
          call: { oi: 123456789, gamma: 0.001 },
          put: { oi: 98765432, gamma: 0.002 },
        },
      ],
    });
    const html = render(<DashboardSummaryStrip model={model} lastUpdated={null} />);
    expect(html).toContain("25,342.85");
    expect(html).toContain("12,34,56,789");
    expect(html).toContain("9,87,65,432");
    expect(html).not.toContain("NaN");
    expect(html).not.toContain("undefined");
  });
});
