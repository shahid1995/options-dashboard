import { describe, it, expect } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import GexCapturedSnapshotsPanel, {
  SnapshotsView,
  STALE_AFTER_MS,
  fmtGexCompact,
  formatCapturedAt,
  ageLabel,
  sourceLabel,
  compareExpiries,
} from "./GexCapturedSnapshotsPanel";

function render(node) {
  return renderToStaticMarkup(node);
}

const NOW = Date.parse("2026-12-25T10:00:00Z");

const snap = (over = {}) => ({
  id: 1,
  symbol: "NIFTY",
  expiry: "2026-12-25",
  dataSource: "api_upload",
  spot: 24250.5,
  callGex: 12000000,
  putGex: -8000000,
  netGex: 4000000,
  availabilityStatus: "available",
  validStrikeCount: 12,
  totalStrikeCount: 12,
  capturedAt: "2026-12-24T09:30:00Z",
  ...over,
});

const SNAPSHOTS = [
  snap({ id: 1, expiry: "2026-12-25", netGex: 4000000, capturedAt: "2026-12-23T09:30:00Z" }),
  snap({
    id: 2,
    expiry: "2027-01-01",
    dataSource: "broker_oauth",
    netGex: -2500000,
    capturedAt: "2026-12-24T09:30:00Z",
  }),
];

describe("GexCapturedSnapshotsPanel — pure view", () => {
  it("states clearly that snapshots are discrete captures, not a time series", () => {
    const html = render(<SnapshotsView snapshots={SNAPSHOTS} now={NOW} />);
    expect(html).toContain("DISCRETE CAPTURES, NOT A TIME SERIES");
    expect(html).toContain("reconstructed Historical GEX");
    expect(html).toContain("not filled with estimates");
  });

  it("renders snapshot rows with provenance, expiry and GEX values", () => {
    const html = render(<SnapshotsView snapshots={SNAPSHOTS} now={NOW} />);
    expect(html).toContain("API upload");
    expect(html).toContain("Broker OAuth");
    expect(html).toContain("2026-12-25");
    expect(html).toContain("2027-01-01");
    expect(html).toContain("+₹40.00 L");
    expect(html).toContain("−₹25.00 L");
    expect(html).toContain("available");
    expect(html).toContain("24,250.50");
  });

  it("shows an empty state with the symbol and no fabricated values", () => {
    const html = render(<SnapshotsView symbol="BANKNIFTY" snapshots={[]} now={NOW} />);
    expect(html).toContain("No captured GEX snapshots for BANKNIFTY");
    expect(html).toContain("not missing historical data");
    expect(html).not.toContain("<table");
  });

  it("shows a loading state while fetching with no data", () => {
    const html = render(<SnapshotsView snapshots={[]} loading now={NOW} />);
    expect(html).toContain("Loading captured snapshots");
  });

  it("shows an error state without rendering stale data", () => {
    const html = render(
      <SnapshotsView snapshots={SNAPSHOTS} error="Network error" now={NOW} />
    );
    expect(html).toContain("Unable to load captured snapshots");
    expect(html).toContain("Network error");
    expect(html).not.toContain("<table");
  });

  it("shows a login prompt on auth failure", () => {
    const html = render(<SnapshotsView snapshots={[]} authError now={NOW} />);
    expect(html).toContain("Please log in to view your captured GEX snapshots");
  });

  it("renders summary cards from the most recent capture", () => {
    const html = render(<SnapshotsView snapshots={SNAPSHOTS} now={NOW} />);
    expect(html).toContain("LATEST CAPTURE");
    expect(html).toContain("LATEST NET GEX");
    expect(html).toContain("SOURCE");
    // latest snapshot is id 2 (oldest-first input → last is latest)
    expect(html).toContain("−₹25.00 L");
  });

  it("warns when the most recent capture is stale (> 24h)", () => {
    const old = [snap({ capturedAt: "2026-12-20T09:30:00Z" })];
    const html = render(<SnapshotsView snapshots={old} now={NOW} />);
    expect(html).toContain("STALE");
    expect(html).toContain("older than 24 hours");
  });

  it("treats the final row as latest in a capped 500-row window", () => {
    // Simulates GET /gex/snapshots returning the newest 500 captures
    // oldest-first: 499 older rows followed by one fresh newest row.
    const oldBase = Date.parse("2026-12-20T09:00:00Z");
    const cappedWindow = Array.from({ length: 500 }, (_, i) =>
      snap({
        id: i + 1,
        netGex: 1000000,
        capturedAt: new Date(oldBase + i * 60000).toISOString(),
      })
    );
    cappedWindow[499] = snap({
      id: 500,
      netGex: 40000000,
      capturedAt: "2026-12-25T09:00:00Z",
    });

    const html = render(<SnapshotsView snapshots={cappedWindow} now={NOW} />);
    expect(html).toContain("+₹4.00 Cr");
    expect(html).toContain("1h ago");
    expect(html).not.toContain("STALE —");
  });

  it("does not warn stale for a fresh capture", () => {
    const fresh = [snap({ capturedAt: "2026-12-25T09:00:00Z" })];
    const html = render(<SnapshotsView snapshots={fresh} now={NOW} />);
    expect(html).not.toContain("STALE —");
  });

  it("filters rows by expiry when an expiry filter is selected", () => {
    const html = render(
      <SnapshotsView
        snapshots={SNAPSHOTS}
        expiryFilter="2027-01-01"
        now={NOW}
      />
    );
    expect(html).toContain("Broker OAuth");
    expect(html).not.toContain("API upload");
    // Summary still reflects the full loaded set.
    expect(html).toContain("shown: 1");
  });

  it("renders a no-match state for an expiry filter with zero matches", () => {
    const html = render(
      <SnapshotsView snapshots={SNAPSHOTS} expiryFilter="2099-01-01" now={NOW} />
    );
    expect(html).toContain("No snapshots for expiry 2099-01-01");
  });

  it("renders an expiry selector only when multiple expiries exist", () => {
    const single = render(
      <SnapshotsView snapshots={[snap()]} now={NOW} />
    );
    expect(single).not.toContain("Filter snapshots by expiry");
    const multi = render(<SnapshotsView snapshots={SNAPSHOTS} now={NOW} />);
    expect(multi).toContain("Filter snapshots by expiry");
  });

  it("orders expiry options chronologically, not lexicographically", () => {
    // Default string sort would put "2026-10-01" before "2026-9-5".
    const sorted = ["2026-10-01", "2026-9-5", "2027-01-01"].sort(
      compareExpiries
    );
    expect(sorted).toEqual(["2026-9-5", "2026-10-01", "2027-01-01"]);

    const mixed = [
      snap({ id: 10, expiry: "2026-10-01", capturedAt: "2026-12-24T09:30:00Z" }),
      snap({ id: 11, expiry: "2026-9-5", capturedAt: "2026-12-24T09:30:00Z" }),
    ];
    const html = render(<SnapshotsView snapshots={mixed} now={NOW} />);
    expect(html).toContain("Filter snapshots by expiry");
    const sept = html.indexOf('value="2026-9-5"');
    const oct = html.indexOf('value="2026-10-01"');
    expect(sept).toBeGreaterThan(-1);
    expect(oct).toBeGreaterThan(-1);
    expect(sept).toBeLessThan(oct);
  });

  it("falls back to locale ordering for non-date expiry labels", () => {
    expect(["Z-series", "A-series"].sort(compareExpiries)).toEqual([
      "A-series",
      "Z-series",
    ]);
  });

  it("renders the symbol selector with the active symbol pressed", () => {
    const html = render(
      <SnapshotsView symbol="BANKNIFTY" snapshots={[]} now={NOW} />
    );
    expect(html).toContain("NIFTY");
    expect(html).toContain("BANKNIFTY");
    expect(html).toContain('aria-pressed="true"');
  });

  it("renders mobile cards instead of a table on small screens", () => {
    const html = render(<SnapshotsView snapshots={SNAPSHOTS} isMobile now={NOW} />);
    expect(html).not.toContain("<table");
    expect(html).toContain("NET");
    expect(html).toContain("CALL");
    expect(html).toContain("PUT");
  });

  it("never fabricates a value when net GEX is null", () => {
    const html = render(
      <SnapshotsView
        snapshots={[snap({ netGex: null, callGex: null, putGex: null })]}
        now={NOW}
      />
    );
    expect(html).toContain("—");
    expect(html).not.toContain("NaN");
  });

  it("renders a refresh control when onRefresh is provided", () => {
    const html = render(
      <SnapshotsView snapshots={SNAPSHOTS} onRefresh={() => {}} now={NOW} />
    );
    expect(html).toContain("Refresh");
  });
});

describe("GexCapturedSnapshotsPanel — helpers", () => {
  it("maps known sources and falls back safely", () => {
    expect(sourceLabel("api_upload")).toBe("API upload");
    expect(sourceLabel("analytics_token")).toBe("Analytics token");
    expect(sourceLabel("broker_oauth")).toBe("Broker OAuth");
    expect(sourceLabel("something_new")).toBe("something_new");
    expect(sourceLabel(null)).toBe("Unknown source");
  });

  it("formats GEX compactly and returns — for missing values", () => {
    expect(fmtGexCompact(null)).toBe("—");
    expect(fmtGexCompact(undefined)).toBe("—");
    expect(fmtGexCompact(NaN)).toBe("—");
    expect(fmtGexCompact(0)).toBe("+₹0");
    expect(fmtGexCompact(15000000)).toBe("+₹1.50 Cr");
    expect(fmtGexCompact(-250000)).toBe("−₹2.50 L");
  });

  it("formats capture timestamps in IST and handles invalid input", () => {
    const s = formatCapturedAt("2026-12-24T09:30:00Z");
    expect(s).toContain("IST");
    expect(s).toContain("2026");
    expect(formatCapturedAt(null)).toBe("Unknown time");
    expect(formatCapturedAt("not-a-date")).toBe("Unknown time");
  });

  it("computes relative age labels", () => {
    expect(ageLabel("2026-12-24T09:30:00Z", NOW)).toBe("1d ago");
    expect(ageLabel("2026-12-25T09:30:00Z", NOW)).toBe("30m ago");
    expect(ageLabel("2026-12-25T09:59:40Z", NOW)).toBe("just now");
    expect(ageLabel(null, NOW)).toBe(null);
  });

  it("stale threshold is 24 hours", () => {
    expect(STALE_AFTER_MS).toBe(24 * 60 * 60 * 1000);
  });

  it("exports the stateful default component", () => {
    expect(typeof GexCapturedSnapshotsPanel).toBe("function");
  });
});
