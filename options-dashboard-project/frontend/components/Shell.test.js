import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next/navigation", () => ({
  usePathname: () => "/dashboard",
  useRouter: () => ({ replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

const mockGetMarketStatus = vi.fn();

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn().mockResolvedValue({ logged_in: false }),
  getMe: vi.fn(),
  getMarketStatus: (...args) => mockGetMarketStatus(...args),
  logoutUser: vi.fn(),
  loginEmail: vi.fn(),
  registerEmail: vi.fn(),
  loginGoogle: vi.fn(),
}));

let Shell;
let normalizeMarketStatus;

beforeEach(async () => {
  vi.clearAllMocks();
  vi.resetModules();
  mockGetMarketStatus.mockReset();
  const mod = await import("./Shell");
  Shell = mod.default;
  normalizeMarketStatus = mod.normalizeMarketStatus;
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("Shell market status indicator", () => {
  it("exports a React component", () => {
    expect(Shell).toBeDefined();
    expect(typeof Shell).toBe("function");
  });

  it("displays UNKNOWN initially before the API responds", () => {
    mockGetMarketStatus.mockReturnValue(new Promise(() => {}));
    const html = renderToStaticMarkup(React.createElement(Shell, null, "x"));
    expect(html).toContain("MARKET UNKNOWN");
  });

  it("normalizes a valid OPEN response to open", () => {
    expect(normalizeMarketStatus({ status: "open", open: true })).toBe("open");
  });

  it("normalizes a valid CLOSED response to closed", () => {
    expect(normalizeMarketStatus({ status: "closed", open: false })).toBe("closed");
  });

  it("keeps UNKNOWN for an explicit backend UNKNOWN", () => {
    expect(normalizeMarketStatus({ status: "unknown" })).toBe("unknown");
  });

  it("returns UNKNOWN for a failed/missing response", () => {
    expect(normalizeMarketStatus(null)).toBe("unknown");
    expect(normalizeMarketStatus(undefined)).toBe("unknown");
    expect(normalizeMarketStatus({})).toBe("unknown");
  });

  it("returns UNKNOWN for a missing status field", () => {
    expect(normalizeMarketStatus({ open: true })).toBe("unknown");
    expect(normalizeMarketStatus({ tradeDate: "2026-12-25" })).toBe("unknown");
  });

  it("returns UNKNOWN for malformed or unsupported values", () => {
    expect(normalizeMarketStatus({ status: "OPEN" })).toBe("unknown");
    expect(normalizeMarketStatus({ status: "foo" })).toBe("unknown");
    expect(normalizeMarketStatus({ status: 42 })).toBe("unknown");
    expect(normalizeMarketStatus("open")).toBe("unknown");
  });

  it("does not trust a contradictory OPEN payload", () => {
    expect(normalizeMarketStatus({ status: "open", open: false })).toBe("unknown");
  });

  it("does not trust a contradictory CLOSED payload", () => {
    expect(normalizeMarketStatus({ status: "closed", open: true })).toBe("unknown");
  });

  it("does not derive openness from a bare open flag", () => {
    expect(normalizeMarketStatus({ open: true })).toBe("unknown");
    expect(normalizeMarketStatus({ open: false })).toBe("unknown");
  });

  it("does not infer openness from the local clock", () => {
    const source = readFileSync(new URL("./Shell.js", import.meta.url), "utf8");
    expect(source).not.toMatch(/new Date\(\)/);
    expect(source).not.toMatch(/getHours\(\)/);
    expect(source).not.toMatch(/getDay\(\)/);
  });

  it("consumes the shared market-status source instead of polling on its own", () => {
    const source = readFileSync(new URL("./Shell.js", import.meta.url), "utf8");
    expect(source).toContain("MarketStatusProvider");
    expect(source).toContain("useMarketStatus");
    expect(source).not.toContain("setInterval");
    expect(source).not.toContain("getMarketStatus");
  });

  it("does not expose the removed unused aliases", async () => {
    const mod = await import("./Shell");
    expect(mod.parseMarketStatus).toBeUndefined();
    expect(mod.resolveMarketStatus).toBeUndefined();
  });

  it("gives the auth effect its own cancellation lifecycle", () => {
    const source = readFileSync(new URL("./Shell.js", import.meta.url), "utf8");
    expect(source).not.toContain("marketStatusMounted");
    expect(source).not.toContain("marketStatusInFlight");
  });
});
