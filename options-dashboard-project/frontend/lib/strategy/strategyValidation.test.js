import { describe, it, expect } from "vitest";
import { validateLeg, validateStrategy, validateExecution, buildDynamicExecutionLegs, validateDynamicTemplateExecution } from "./strategyValidation";
import { MARKET_CLOSED_MSG, MARKET_UNKNOWN_MSG } from "../marketStatus";

const leg = (overrides = {}) => ({ type: "call", action: "buy", strike: 25000, qty: 1, expiry: "2026-08-28", price: 200, ...overrides });

describe("validateLeg", () => {
  it("accepts a well-formed leg", () => {
    expect(validateLeg(leg())).toEqual({ valid: true, issues: [] });
  });

  it("rejects a missing leg", () => {
    expect(validateLeg(null).valid).toBe(false);
  });

  it("rejects invalid type and action", () => {
    expect(validateLeg(leg({ type: "future" })).valid).toBe(false);
    expect(validateLeg(leg({ action: "short" })).valid).toBe(false);
  });

  it("rejects non-positive or non-numeric strikes", () => {
    expect(validateLeg(leg({ strike: 0 })).valid).toBe(false);
    expect(validateLeg(leg({ strike: "" })).valid).toBe(false);
    expect(validateLeg(leg({ strike: "abc" })).valid).toBe(false);
  });

  it("rejects quantities below 1", () => {
    expect(validateLeg(leg({ qty: 0 })).valid).toBe(false);
    expect(validateLeg(leg({ qty: -2 })).valid).toBe(false);
  });

  it("rejects a missing expiry", () => {
    const { valid, issues } = validateLeg(leg({ expiry: null }));
    expect(valid).toBe(false);
    expect(issues).toContain("Expiry is missing.");
  });

  it("rejects missing, negative or non-numeric premiums", () => {
    expect(validateLeg(leg({ price: undefined })).valid).toBe(false);
    expect(validateLeg(leg({ price: -5 })).valid).toBe(false);
    expect(validateLeg(leg({ price: "abc" })).valid).toBe(false);
    expect(validateLeg(leg({ price: 0 })).valid).toBe(true); // zero premium is valid
  });

  it("lists every issue found", () => {
    const { valid, issues } = validateLeg({ type: "x", action: "y", strike: 0, qty: 0, expiry: null, price: -1 });
    expect(valid).toBe(false);
    expect(issues).toHaveLength(6);
  });
});

describe("validateStrategy", () => {
  it("accepts a non-empty list of valid legs", () => {
    expect(validateStrategy([leg(), leg({ type: "put", strike: 24900 })]).valid).toBe(true);
  });

  it("rejects an empty or non-array strategy", () => {
    expect(validateStrategy([]).valid).toBe(false);
    expect(validateStrategy(null).valid).toBe(false);
  });

  it("labels per-leg issues with their index and an actionable message", () => {
    const { issues } = validateStrategy([leg(), leg({ qty: 0 })]);
    expect(issues).toEqual(["Leg 2: Quantity must be at least 1."]);
  });
});

describe("validateExecution — pre-execution gate", () => {
  const validLegs = [leg(), leg({ type: "put", strike: 24900 })];
  const chains = { "2026-08-28": [24900, 25000] };
  const expiries = ["2026-08-28"];
  // Friday 2026-08-14 10:00 IST — deterministic open clock before all expiries.
  const openNow = new Date(Date.UTC(2026, 7, 14, 4, 30, 0));

  it("a valid strategy with a verified open market can proceed", () => {
    const r = validateExecution(validLegs, { marketStatus: { status: "open" }, chains, expiries, now: openNow });
    expect(r.valid).toBe(true);
    expect(r.issues).toEqual([]);
  });

  it("a closed market blocks execution", () => {
    const r = validateExecution(validLegs, { marketStatus: { status: "closed" }, chains, expiries });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Market is closed. Paper order was not executed.");
  });

  it("an unknown market status blocks execution (never treated as open)", () => {
    const r = validateExecution(validLegs, { marketStatus: { status: "unknown" }, chains, expiries });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Unable to verify market status. Order was not executed.");
  });

  it("a missing market status blocks execution (no status is never open)", () => {
    const r = validateExecution(validLegs, { chains, expiries });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Unable to verify market status. Order was not executed.");
  });

  it("an invalid strategy cannot execute even when the market is open", () => {
    const r = validateExecution([leg({ qty: 0 })], { marketStatus: { status: "open" }, chains, expiries, now: openNow });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Leg 1: Quantity must be at least 1.");
  });

  it("flags strikes that are missing from the loaded chain", () => {
    const r = validateExecution([leg({ strike: 25100 })], { marketStatus: { status: "open" }, chains, expiries, now: openNow });
    expect(r.issues).toContain("Leg 1: Strike 25100 is not available in the 2026-08-28 chain.");
  });

  it("flags expiries whose chain data is not loaded", () => {
    const r = validateExecution([leg({ expiry: "2026-09-04" })], { marketStatus: { status: "open" }, chains, expiries, now: openNow });
    expect(r.issues).toContain("Leg 1: Chain data for expiry 2026-09-04 is not loaded.");
  });

  it("flags expiries that are not available at all", () => {
    const r = validateExecution([leg({ expiry: "2027-01-01" })], { marketStatus: { status: "open" }, chains, expiries, now: openNow });
    expect(r.issues).toContain("Leg 1: Expiry 2027-01-01 is not available.");
  });

  it("skips chain checks when no chain map is provided (analysis mode)", () => {
    const r = validateExecution(validLegs, { marketStatus: { status: "open" }, now: openNow });
    expect(r.valid).toBe(true);
  });
});

describe("validateExecution — multi-expiry chain requirements (Phase 2.1)", () => {
  // Calendar-style spread: primary expiry + a second (far) expiry.
  const calendarLegs = [
    leg({ expiry: "2026-08-28" }),
    leg({ expiry: "2026-09-04", type: "call", strike: 25000, action: "sell", price: 180 }),
  ];
  const bothChains = {
    "2026-08-28": [25000],
    "2026-09-04": [25000],
  };
  const expiriesAll = ["2026-08-28", "2026-09-04"];
  const openNow = new Date(Date.UTC(2026, 7, 14, 4, 30, 0));

  it("a same-expiry strategy requires only its one chain", () => {
    const r = validateExecution([leg(), leg({ type: "put", strike: 24900 })], {
      marketStatus: { status: "open" },
      chains: { "2026-08-28": [24900, 25000] },
      expiries: ["2026-08-28"],
      now: openNow,
    });
    expect(r.valid).toBe(true);
    expect(r.issues).toEqual([]);
  });

  it("a missing secondary chain blocks execution", () => {
    const r = validateExecution(calendarLegs, {
      marketStatus: { status: "open" },
      chains: { "2026-08-28": [25000] },
      expiries: expiriesAll,
      now: openNow,
    });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Leg 2: Chain data for expiry 2026-09-04 is not loaded.");
  });

  it("loading the secondary chain clears the chain-missing error", () => {
    const r = validateExecution(calendarLegs, {
      marketStatus: { status: "open" },
      chains: bothChains,
      expiries: expiriesAll,
      now: openNow,
    });
    expect(r.valid).toBe(true);
    expect(r.issues).toEqual([]);
  });

  it("market CLOSED still blocks execution when every chain is available", () => {
    const r = validateExecution(calendarLegs, {
      marketStatus: { status: "closed" },
      chains: bothChains,
      expiries: expiriesAll,
    });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Market is closed. Paper order was not executed.");
    expect(r.issues.some((m) => m.includes("not loaded"))).toBe(false);
  });

  it("a missing secondary chain is never bypassed by an unknown market status", () => {
    const r = validateExecution(calendarLegs, {
      marketStatus: { status: "unknown" },
      chains: { "2026-08-28": [25000] },
      expiries: expiriesAll,
    });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Unable to verify market status. Order was not executed.");
    expect(r.issues).toContain("Leg 2: Chain data for expiry 2026-09-04 is not loaded.");
  });
});

describe("validateExecution — contract-specific NSE hours (effective 2026-12-07)", () => {
  // 2026-08-27 15:30:00 IST = 10:00 UTC.
  const atExpiryCutoff = new Date(Date.UTC(2026, 7, 27, 10, 0, 0));
  const atExpiryOpen = new Date(Date.UTC(2026, 7, 27, 9, 59, 59));
  const chains = {
    "2026-08-27": [25000],
    "2026-09-24": [25000],
  };
  const expiries = ["2026-08-27", "2026-09-24"];

  it("still accepts an ordinary non-expiring index contract at 15:30:00", () => {
    const r = validateExecution([leg({ expiry: "2026-09-24" })], {
      marketStatus: { status: "open" },
      chains,
      expiries,
      now: atExpiryCutoff,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(true);
    expect(r.issues).toEqual([]);
  });

  it("blocks an expiring index contract at 15:30:00 on its expiry day", () => {
    const r = validateExecution([leg({ expiry: "2026-08-27" })], {
      marketStatus: { status: "open" },
      chains,
      expiries,
      now: atExpiryCutoff,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Expiring index derivative contract ceased trading at 15:30 IST on its expiry day. Paper order was not executed.");
    expect(r.issues).not.toContain(MARKET_CLOSED_MSG);
  });

  it("reports an expired contract as contract-specific, not market closed", () => {
    // 2026-08-28 10:00 IST; the contract expired on 2026-08-27.
    const afterExpiry = new Date(Date.UTC(2026, 7, 28, 4, 30, 0));
    const r = validateExecution([leg({ expiry: "2026-08-27" })], {
      marketStatus: { status: "open" },
      now: afterExpiry,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Contract expiry 2026-08-27 is before the trade date 2026-08-28 — contract is no longer eligible. Paper order was not executed.");
    expect(r.issues).not.toContain(MARKET_CLOSED_MSG);
    expect(r.issues).not.toContain(MARKET_UNKNOWN_MSG);
  });

  it("accepts an expiring index contract at 15:29:59", () => {
    const r = validateExecution([leg({ expiry: "2026-08-27" })], {
      marketStatus: { status: "open" },
      chains,
      expiries,
      now: atExpiryOpen,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(true);
  });

  it("allows a stock derivative on its expiry day at 15:30:00", () => {
    const r = validateExecution([leg({ expiry: "2026-08-27" })], {
      marketStatus: { status: "open" },
      chains,
      expiries,
      now: atExpiryCutoff,
      symbol: "RELIANCE",
    });
    expect(r.valid).toBe(true);
  });

  it("rejects the whole multi-leg group if one index leg is expiring at 15:30:00", () => {
    const mixed = [
      leg({ expiry: "2026-08-27" }),
      leg({ expiry: "2026-09-24", type: "put", strike: 24900 }),
    ];
    const r = validateExecution(mixed, {
      marketStatus: { status: "open" },
      chains: { "2026-08-27": [25000], "2026-09-24": [24900, 25000] },
      expiries,
      now: atExpiryCutoff,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Expiring index derivative contract ceased trading at 15:30 IST on its expiry day. Paper order was not executed.");
    expect(r.issues).not.toContain(MARKET_CLOSED_MSG);
  });

  it("does not override a verified backend open after the local 15:45 close", () => {
    const afterLocalClose = new Date(Date.UTC(2026, 7, 27, 10, 20, 0)); // 15:50 IST
    const r = validateExecution([leg({ expiry: "2026-09-24" })], {
      marketStatus: { status: "open" },
      chains,
      expiries,
      now: afterLocalClose,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(true);
    expect(r.issues).toEqual([]);
  });

  it("treats malformed expiry as unknown even when backend reports open", () => {
    const malformed = validateExecution([leg({ expiry: "not-a-date" })], {
      marketStatus: { status: "open" },
      now: atExpiryCutoff,
      symbol: "NIFTY",
    });
    expect(malformed.valid).toBe(false);
    expect(malformed.issues).toContain("Contract expiry is missing or malformed; execution eligibility cannot be verified. Paper order was not executed.");
    expect(malformed.issues).not.toContain(MARKET_UNKNOWN_MSG);
  });

  it("allows a special Sunday session when the backend verifies open", () => {
    // Sunday 2026-11-08 14:30 IST = 09:00 UTC; NSE Muhurat F&O session.
    const sundayMuhurat = new Date(Date.UTC(2026, 10, 8, 9, 0, 0));
    const r = validateExecution([leg({ expiry: "2026-11-26" })], {
      marketStatus: { status: "open" },
      chains: { "2026-11-26": [25000] },
      expiries: ["2026-11-26"],
      now: sundayMuhurat,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(true);
    expect(r.issues).toEqual([]);
  });

  it("allows a holiday special session when the backend verifies open", () => {
    // Tuesday 2025-10-21 14:00 IST = 08:30 UTC; Diwali Muhurat F&O session.
    const holidayMuhurat = new Date(Date.UTC(2025, 9, 21, 8, 30, 0));
    const r = validateExecution([leg({ expiry: "2025-10-30" })], {
      marketStatus: { status: "open" },
      chains: { "2025-10-30": [25000] },
      expiries: ["2025-10-30"],
      now: holidayMuhurat,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(true);
    expect(r.issues).toEqual([]);
  });

  it("still blocks an expiring index contract on a special session after 15:30", () => {
    // Sunday 2026-11-08 15:30 IST = 10:00 UTC.
    const specialCutoff = new Date(Date.UTC(2026, 10, 8, 10, 0, 0));
    const r = validateExecution([leg({ expiry: "2026-11-08" })], {
      marketStatus: { status: "open" },
      chains: { "2026-11-08": [25000] },
      expiries: ["2026-11-08"],
      now: specialCutoff,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Expiring index derivative contract ceased trading at 15:30 IST on its expiry day. Paper order was not executed.");
    expect(r.issues).not.toContain(MARKET_CLOSED_MSG);
  });

  it("unknown market status remains blocked even with valid contracts", () => {
    const r = validateExecution([leg({ expiry: "2026-09-24" })], {
      marketStatus: { status: "unknown" },
      chains,
      expiries,
      now: atExpiryCutoff,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Unable to verify market status. Order was not executed.");
  });
});

describe("validateDynamicTemplateExecution — resolved legs by position", () => {
  // 2026-08-27 15:30:00 IST = 10:00 UTC; expiry cutoff for an index contract
  // that expires that day.
  const atExpiryCutoff = new Date(Date.UTC(2026, 7, 27, 10, 0, 0));
  const staleExpiry = "2026-08-20";
  const freshExpiry = "2026-09-24";

  const builderLegs = [
    { ...leg({ expiry: staleExpiry }), position: 0 },
    { ...leg({ expiry: staleExpiry, type: "put", strike: 24900 }), position: 1 },
  ];

  const resolution = {
    status: "RESOLVED",
    // Deliberately reversed order: positions, not array indexes, bind legs.
    legs: [
      { position: 1, resolved_strike: 24950, resolved_expiry: freshExpiry, current_price: 75 },
      { position: 0, resolved_strike: 25050, resolved_expiry: freshExpiry, current_price: 125 },
    ],
  };

  it("binds resolved contracts to builder legs by stable position", () => {
    const mapped = buildDynamicExecutionLegs(builderLegs, resolution);
    expect(mapped.valid).toBe(true);
    expect(mapped.legs[0]).toMatchObject({
      position: 0,
      type: "call",
      strike: 25050,
      expiry: freshExpiry,
      price: 125,
    });
    expect(mapped.legs[1]).toMatchObject({
      position: 1,
      type: "put",
      strike: 24950,
      expiry: freshExpiry,
      price: 75,
    });
  });

  it("does not falsely reject an eligible newly resolved expiry absent from the old cache", () => {
    // The saved builder expiry (2026-08-20) is already expired at this clock.
    // The dynamic branch must evaluate the fresh resolved expiry instead.
    const staleValidation = validateExecution(builderLegs, {
      marketStatus: { status: "open" },
      chains: { [staleExpiry]: [25000, 24900] },
      expiries: [staleExpiry],
      now: atExpiryCutoff,
      symbol: "NIFTY",
    });
    expect(staleValidation.valid).toBe(false);

    const dynamicValidation = validateDynamicTemplateExecution(builderLegs, {
      resolution,
      marketStatus: { status: "open" },
      now: atExpiryCutoff,
      symbol: "NIFTY",
    });
    expect(dynamicValidation.valid).toBe(true);
    expect(dynamicValidation.issues).toEqual([]);
  });

  it("keeps an ineligible resolved contract blocked", () => {
    const expiringResolution = {
      status: "RESOLVED",
      legs: [
        { position: 0, resolved_strike: 25050, resolved_expiry: "2026-08-27", current_price: 125 },
        { position: 1, resolved_strike: 24950, resolved_expiry: freshExpiry, current_price: 75 },
      ],
    };
    const r = validateDynamicTemplateExecution(builderLegs, {
      resolution: expiringResolution,
      marketStatus: { status: "open" },
      now: atExpiryCutoff,
      symbol: "NIFTY",
    });
    expect(r.valid).toBe(false);
    expect(r.issues).toContain("Expiring index derivative contract ceased trading at 15:30 IST on its expiry day. Paper order was not executed.");
    expect(r.issues).not.toContain(MARKET_CLOSED_MSG);
  });

  it("fails closed when builder or resolved positions are missing or duplicated", () => {
    const missingPosition = validateDynamicTemplateExecution(
      builderLegs.map(({ position, ...rest }) => rest),
      { resolution, marketStatus: { status: "open" }, now: atExpiryCutoff, symbol: "NIFTY" }
    );
    expect(missingPosition.valid).toBe(false);
    expect(missingPosition.issues).toContain("Dynamic template leg positions are missing or duplicated; re-resolve the template before executing.");

    const duplicateResolution = {
      status: "RESOLVED",
      legs: [
        { position: 0, resolved_strike: 25050, resolved_expiry: freshExpiry, current_price: 125 },
        { position: 0, resolved_strike: 24950, resolved_expiry: freshExpiry, current_price: 75 },
      ],
    };
    const duplicate = buildDynamicExecutionLegs(builderLegs, duplicateResolution);
    expect(duplicate.valid).toBe(false);
    expect(duplicate.issues).toContain("Dynamic template leg positions are missing or duplicated; re-resolve the template before executing.");
  });

  it("fails closed when resolution is loading, failed, or missing legs", () => {
    expect(validateDynamicTemplateExecution(builderLegs, { loading: true }).valid).toBe(false);
    expect(validateDynamicTemplateExecution(builderLegs, { error: "Resolution failed" }).issues).toContain("Resolution failed");
    const failed = validateDynamicTemplateExecution(builderLegs, {
      resolution: { status: "FAILED", legs: [] },
      marketStatus: { status: "open" },
      now: atExpiryCutoff,
      symbol: "NIFTY",
    });
    expect(failed.valid).toBe(false);
    expect(failed.issues).toContain("Resolve the dynamic template before executing.");
  });
});
