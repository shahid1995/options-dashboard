import { describe, expect, it, vi } from "vitest";

import {
  INDICES,
  INDICES_DEFAULT,
  INDICES_ORDER,
  INDICES_SET,
  isIndexSymbol,
  MARKET_CLOSE_MINUTES,
  MARKET_OPEN_MINUTES,
  NSE_HOLIDAYS,
  NSE_TRADING_HOLIDAYS,
  isNseHoliday,
  isWeekend,
  marketStatus,
  marketStatusLabel,
  priceModeLabel,
  sessionStateLabel,
  expiryDayCloseMinutes,
  isIndexUnderlying,
  segmentForSymbol,
  isMarketOpen,
  isMarketClosed,
  isPreOpen,
  isPostClose,
  marketStatusBadge,
  MARKET_STATUS_LABELS,
  PRICE_MODE_LABELS,
  SESSION_STATE_LABELS,
} from "./marketStatus";

describe("marketStatus module", () => {
  it("exports the supported index underlyings", () => {
    expect(INDICES).toEqual(["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"]);
    expect(INDICES_DEFAULT).toBe("NIFTY");
    expect(INDICES_ORDER).toEqual(INDICES);
    expect(INDICES_SET.size).toBe(5);
  });

  it("detects index symbols and underlyings", () => {
    expect(isIndexSymbol("NIFTY")).toBe(true);
    expect(isIndexSymbol("BANKNIFTY")).toBe(true);
    expect(isIndexSymbol("FINNIFTY")).toBe(true);
    expect(isIndexSymbol("MIDCPNIFTY")).toBe(true);
    expect(isIndexSymbol("NIFTYNXT50")).toBe(true);
    expect(isIndexSymbol("RELIANCE")).toBe(false);
    expect(isIndexUnderlying("NIFTY")).toBe(true);
    expect(isIndexUnderlying("BANKNIFTY")).toBe(true);
    expect(segmentForSymbol("NIFTY")).toBe("INDEX_DERIVATIVES");
    expect(segmentForSymbol("RELIANCE")).toBe("STOCK_DERIVATIVES");
  });

  it("reports market open during continuous session", () => {
    const d = new Date("2025-01-06T10:30:00+05:30");
    const s = marketStatus(d);
    expect(s.status).toBe("open");
    expect(s.sessionState).toBe("OPEN");
    expect(isMarketOpen(d)).toBe(true);
    expect(isMarketClosed(d)).toBe(false);
  });

  it("reports market closed on weekend", () => {
    const d = new Date("2025-01-04T10:30:00+05:30"); // Saturday
    const s = marketStatus(d);
    expect(s.status).toBe("closed");
    expect(isWeekend(d)).toBe(true);
  });

  it("reports market closed on NSE holiday", () => {
    const d = new Date("2025-01-26T10:30:00+05:30"); // Republic Day
    const s = marketStatus(d);
    expect(s.status).toBe("closed");
    expect(isNseHoliday(d)).toBe(true);
  });

  it("reports pre-open before market open", () => {
    const d = new Date("2025-01-06T09:00:00+05:30");
    const s = marketStatus(d);
    expect(s.status).toBe("closed");
    expect(isPreOpen(d)).toBe(true);
  });

  it("reports post-close after market close", () => {
    const d = new Date("2025-01-06T16:00:00+05:30");
    const s = marketStatus(d);
    expect(s.status).toBe("closed");
    expect(isPostClose(d)).toBe(true);
  });

  it("expiry day close at 15:30 for index derivatives", () => {
    const d = new Date("2025-01-02T15:20:00+05:30");
    expect(expiryDayCloseMinutes("INDEX_DERIVATIVES")).toBe(15 * 60 + 30);
  });

  it("marketStatusBadge returns badge info", () => {
    const d = new Date("2025-01-06T10:30:00+05:30");
    const badge = marketStatusBadge(d);
    expect(badge).toBeDefined();
    expect(typeof badge.label).toBe("string");
  });

  it("marketStatusLabel returns string", () => {
    const d = new Date("2025-01-06T10:30:00+05:30");
    expect(typeof marketStatusLabel(d)).toBe("string");
  });

  it("sessionStateLabel returns string", () => {
    const d = new Date("2025-01-06T10:30:00+05:30");
    expect(typeof sessionStateLabel(d)).toBe("string");
  });

  it("priceModeLabel returns string", () => {
    const d = new Date("2025-01-06T10:30:00+05:30");
    expect(typeof priceModeLabel(d)).toBe("string");
  });

  it("MARKET_STATUS_LABELS has open and closed", () => {
    expect(MARKET_STATUS_LABELS.open).toBeDefined();
    expect(MARKET_STATUS_LABELS.closed).toBeDefined();
  });

  it("PRICE_MODE_LABELS and SESSION_STATE_LABELS defined", () => {
    expect(PRICE_MODE_LABELS).toBeDefined();
    expect(SESSION_STATE_LABELS).toBeDefined();
  });

  it("MARKET_OPEN_MINUTES and MARKET_CLOSE_MINUTES are numbers", () => {
    expect(typeof MARKET_OPEN_MINUTES).toBe("number");
    expect(typeof MARKET_CLOSE_MINUTES).toBe("number");
  });

  it("NSE_HOLIDAYS is a Set", () => {
    expect(NSE_HOLIDAYS instanceof Set).toBe(true);
  });

  it("NSE_TRADING_HOLIDAYS alias", () => {
    expect(NSE_TRADING_HOLIDAYS).toBe(NSE_HOLIDAYS);
  });
});
