import { describe, it, expect } from "vitest";
import {
  nseCalendarStatus,
  istDateIso,
  MARKET_STATUS_LABELS,
  MARKET_CLOSED_MSG,
  MARKET_UNKNOWN_MSG,
  priceModeLabel,
  sessionStateLabel,
  SESSION_DEFINITIONS,
  SESSION_STATES,
  INDEX_DERIVATIVES,
  EQUITY_CASH,
  EQUITY_DERIVATIVES,
  STOCK_DERIVATIVES,
  segmentForSymbol,
  isIndexSymbol,
  contractEligibility,
  MARKET_CLOSE_MINUTES,
  INDEX_EXPIRY_DAY_CLOSE_MINUTES,
} from "./marketStatus";

// Helper: build a Date whose wall-clock time in IST is what we want.
// IST = UTC + 05:30, so 10:00 IST = 04:30 UTC.
const ist = (y, m, d, hh, mm, ss = 0) => new Date(Date.UTC(y, m - 1, d, hh - 5, mm - 30, ss));

describe("nseCalendarStatus", () => {
  it("is open during market hours on a weekday", () => {
    // Friday 2026-08-14 10:00 IST.
    expect(nseCalendarStatus(ist(2026, 8, 14, 10, 0)).status).toBe("open");
  });

  it("is closed before 09:15", () => {
    expect(nseCalendarStatus(ist(2026, 8, 14, 9, 14)).status).toBe("closed");
  });

  it("is open at exactly 09:15", () => {
    expect(nseCalendarStatus(ist(2026, 8, 14, 9, 15)).status).toBe("open");
  });

  it("is open at 15:30 for an ordinary index contract", () => {
    expect(nseCalendarStatus(ist(2026, 8, 14, 15, 30)).status).toBe("open");
  });

  it("is open at 15:44:59 and closed at 15:45:00", () => {
    expect(nseCalendarStatus(ist(2026, 8, 14, 15, 44, 59)).status).toBe("open");
    expect(nseCalendarStatus(ist(2026, 8, 14, 15, 45, 0)).status).toBe("closed");
  });

  it("is closed on Saturday even during market hours", () => {
    const st = nseCalendarStatus(ist(2026, 8, 15, 10, 0));
    expect(st.status).toBe("closed");
    expect(st.reason).toMatch(/Weekend/);
  });

  it("is closed on Sunday", () => {
    expect(nseCalendarStatus(ist(2026, 8, 16, 10, 0)).status).toBe("closed");
  });

  it("is closed on an NSE trading holiday (Republic Day, Monday)", () => {
    const st = nseCalendarStatus(ist(2026, 1, 26, 10, 0));
    expect(st.status).toBe("closed");
    expect(st.reason).toMatch(/holiday/i);
  });

  it("reports the IST trade date", () => {
    const st = nseCalendarStatus(ist(2026, 8, 14, 10, 0));
    expect(st.tradeDate).toBe("2026-08-14");
  });
});

describe("istDateIso", () => {
  it("returns the calendar date in India Standard Time", () => {
    // 2026-08-14 04:30 UTC == 2026-08-14 10:00 IST.
    expect(istDateIso(new Date("2026-08-14T04:30:00Z"))).toBe("2026-08-14");
    // 2026-08-13 23:30 UTC == 2026-08-14 05:00 IST (crosses midnight).
    expect(istDateIso(new Date("2026-08-13T23:30:00Z"))).toBe("2026-08-14");
  });
});

describe("market status copy", () => {
  it("exposes the exact required user-facing messages", () => {
    expect(MARKET_CLOSED_MSG).toBe("Market is closed. Paper order was not executed.");
    expect(MARKET_UNKNOWN_MSG).toBe("Unable to verify market status. Order was not executed.");
    expect(MARKET_STATUS_LABELS.open).toMatch(/MARKET OPEN/);
    expect(MARKET_STATUS_LABELS.closed).toMatch(/MARKET CLOSED/);
    expect(MARKET_STATUS_LABELS.unknown).toMatch(/UNABLE TO VERIFY/);
  });
});

describe("priceModeLabel", () => {
  it("labels live prices only while the market is verified open", () => {
    expect(priceModeLabel("open")).toBe("LIVE");
  });

  it("labels last/closing prices when the market is closed", () => {
    expect(priceModeLabel("closed")).toBe("LAST/CLOSE");
  });

  it("never labels unverifiable prices as live", () => {
    expect(priceModeLabel("unknown")).toBe("UNVERIFIED");
    expect(priceModeLabel(undefined)).toBe("UNVERIFIED");
  });
});

describe("Phase 5.2.1 session awareness", () => {
  it("defines an explicit session per segment (configurable, not hard-coded)", () => {
    const idx = SESSION_DEFINITIONS[INDEX_DERIVATIVES];
    expect(idx).toMatchObject({ segment: INDEX_DERIVATIVES, timezone: "Asia/Kolkata", continuousOpen: "09:15", continuousClose: "15:45", expiryDayClose: "15:30", tradingAllowed: true });
    expect(SESSION_DEFINITIONS[STOCK_DERIVATIVES].continuousClose).toBe("15:45");
    expect(SESSION_DEFINITIONS[EQUITY_CASH].continuousClose).toBe("15:30");
    // The cash segment definition exists but is a DIFFERENT session from
    // index-options continuous trading — never used to enable them.
    expect(SESSION_DEFINITIONS[EQUITY_CASH].segment).toBe(EQUITY_CASH);
    expect(SESSION_DEFINITIONS[EQUITY_DERIVATIVES]).toBeDefined();
    expect(SESSION_DEFINITIONS[STOCK_DERIVATIVES]).toBeDefined();
    expect(SESSION_DEFINITIONS.CURRENCY).toBeDefined();
    expect(SESSION_DEFINITIONS.COMMODITY).toBeDefined();
    expect(SESSION_STATES).toContain("OPEN");
    expect(SESSION_STATES).toContain("CLOSING_AUCTION");
    expect(SESSION_STATES).toContain("TRANSITION");
    expect(SESSION_STATES).toContain("CLOSED");
    expect(SESSION_STATES).toContain("UNKNOWN");
  });

  it("exposes explicit session-state badge labels", () => {
    expect(MARKET_STATUS_LABELS.closing_auction).toMatch(/CLOSING AUCTION/);
    expect(MARKET_STATUS_LABELS.transition).toMatch(/TRANSITION SESSION/);
    expect(sessionStateLabel("OPEN")).toMatch(/MARKET OPEN/); // OPEN uses the status-level label
    expect(sessionStateLabel("CLOSING_AUCTION")).toMatch(/CLOSING AUCTION/);
    expect(sessionStateLabel("TRANSITION")).toMatch(/TRANSITION SESSION/);
    expect(sessionStateLabel(undefined)).toBeNull();
  });

  it("nseCalendarStatus stays segment-aware with the default unchanged", () => {
    // Default segment (INDEX_DERIVATIVES) behavior is unchanged.
    expect(nseCalendarStatus(ist(2026, 8, 14, 10, 0)).status).toBe("open");
    // Cash segment resolves its own continuous window; no invented auction.
    const cash = nseCalendarStatus(ist(2026, 8, 14, 10, 0), EQUITY_CASH);
    expect(cash.status).toBe("open");
    expect(cash.segment).toBe(EQUITY_CASH);
    // After the continuous window the fallback is CLOSED for cash too — the
    // local calendar never invents a closing-auction session.
    expect(nseCalendarStatus(ist(2026, 8, 14, 16, 0), EQUITY_CASH).status).toBe("closed");
    // Cash retains its 15:30 close; ordinary index is still open at 15:30.
    expect(nseCalendarStatus(ist(2026, 8, 14, 15, 30), EQUITY_CASH).status).toBe("closed");
    expect(nseCalendarStatus(ist(2026, 8, 14, 15, 30), INDEX_DERIVATIVES).status).toBe("open");
  });
});

describe("expiry-aware F&O schedule parity (effective 2026-12-07)", () => {
  const expiryDay = (hh, mm, ss = 0) => ist(2026, 8, 27, hh, mm, ss);

  it("exposes the revised close and expiry-cutoff constants", () => {
    expect(MARKET_CLOSE_MINUTES).toBe(15 * 60 + 45);
    expect(INDEX_EXPIRY_DAY_CLOSE_MINUTES).toBe(15 * 60 + 30);
  });

  it("expiring index contract is open at 15:29:59 and closed at 15:30:00 on its expiry day", () => {
    expect(nseCalendarStatus(expiryDay(15, 29, 59), INDEX_DERIVATIVES, { expiries: ["2026-08-27"] }).status).toBe("open");
    expect(nseCalendarStatus(expiryDay(15, 30, 0), INDEX_DERIVATIVES, { expiries: ["2026-08-27"] }).status).toBe("closed");
  });

  it("non-expiring index contract stays open on another contract's expiry day until 15:45", () => {
    const expiries = ["2026-09-24"];
    expect(nseCalendarStatus(expiryDay(15, 30, 0), INDEX_DERIVATIVES, { expiries }).status).toBe("open");
    expect(nseCalendarStatus(expiryDay(15, 44, 59), INDEX_DERIVATIVES, { expiries }).status).toBe("open");
    expect(nseCalendarStatus(expiryDay(15, 45, 0), INDEX_DERIVATIVES, { expiries }).status).toBe("closed");
  });

  it("stock derivative on its expiry day stays open until 15:45", () => {
    const expiries = ["2026-08-27"];
    expect(nseCalendarStatus(expiryDay(15, 30, 0), STOCK_DERIVATIVES, { expiries }).status).toBe("open");
    expect(nseCalendarStatus(expiryDay(15, 44, 59), STOCK_DERIVATIVES, { expiries }).status).toBe("open");
    expect(nseCalendarStatus(expiryDay(15, 45, 0), STOCK_DERIVATIVES, { expiries }).status).toBe("closed");
  });

  it("rejects the whole multi-leg group when one index leg is expiring after 15:30", () => {
    const mixed = ["2026-08-27", "2026-09-24"];
    expect(nseCalendarStatus(expiryDay(15, 30, 0), INDEX_DERIVATIVES, { expiries: mixed }).status).toBe("closed");
    expect(nseCalendarStatus(expiryDay(15, 29, 59), INDEX_DERIVATIVES, { expiries: mixed }).status).toBe("open");
  });

  it("expired, missing or malformed expiry never opens", () => {
    expect(nseCalendarStatus(expiryDay(10, 0), INDEX_DERIVATIVES, { expiries: ["2026-08-20"] }).status).toBe("closed");
    expect(nseCalendarStatus(expiryDay(10, 0), INDEX_DERIVATIVES, { expiries: [null] }).status).toBe("unknown");
    expect(nseCalendarStatus(expiryDay(10, 0), INDEX_DERIVATIVES, { expiries: ["bad-date"] }).status).toBe("unknown");
    expect(nseCalendarStatus(expiryDay(10, 0), INDEX_DERIVATIVES, { expiries: ["2026-02-30"] }).status).toBe("unknown");
  });

  it("weekends and NSE holidays remain closed", () => {
    expect(nseCalendarStatus(ist(2026, 8, 15, 15, 30), INDEX_DERIVATIVES, { expiries: ["2026-08-15"] }).status).toBe("closed");
    expect(nseCalendarStatus(ist(2026, 12, 25, 15, 30), INDEX_DERIVATIVES, { expiries: ["2026-12-25"] }).status).toBe("closed");
  });

  it("classifies index vs stock symbols for contract eligibility", () => {
    expect(segmentForSymbol("NIFTY")).toBe(INDEX_DERIVATIVES);
    expect(segmentForSymbol("BANKNIFTY")).toBe(INDEX_DERIVATIVES);
    expect(segmentForSymbol("RELIANCE")).toBe(STOCK_DERIVATIVES);
    expect(contractEligibility(expiryDay(15, 30, 0), { symbol: "RELIANCE", expiries: ["2026-08-27"] }).eligible).toBe(true);
    expect(contractEligibility(expiryDay(15, 30, 0), { symbol: "NIFTY", expiries: ["2026-08-27"] }).eligible).toBe(false);
    expect(contractEligibility(expiryDay(15, 30, 0), { symbol: "NIFTY", expiries: ["2026-09-24"] }).eligible).toBe(true);
  });
});

describe("isIndexSymbol classification", () => {
  it("classifies index underlyings and numeric derivatives as index", () => {
    expect(isIndexSymbol("NIFTY")).toBe(true);
    expect(isIndexSymbol("BANKNIFTY")).toBe(true);
    expect(isIndexSymbol("NIFTY26OCT24500CE")).toBe(true);
  });
  it("does not classify all-alpha suffixes as index", () => {
    expect(isIndexSymbol("NIFTYBANK")).toBe(false);
    expect(isIndexSymbol("RELIANCE")).toBe(false);
  });
  it("defaults to index for empty/null", () => {
    expect(isIndexSymbol(null)).toBe(true);
    expect(isIndexSymbol("")).toBe(true);
  });
});
