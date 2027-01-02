import { describe, it, expect } from "vitest";
import { analyticsTokenState, isAnalyticsTokenUsable, ANALYTICS_TOKEN_STATES } from "./analyticsToken";

describe("analyticsTokenState", () => {
  it("returns not connected for no status object", () => {
    expect(analyticsTokenState(null)).toBe(ANALYTICS_TOKEN_STATES.NOT_CONNECTED);
    expect(isAnalyticsTokenUsable(null)).toBe(false);
  });

  it("returns not connected when has_analytics_token is false", () => {
    const status = { has_analytics_token: false, status: "connected" };
    expect(analyticsTokenState(status)).toBe(ANALYTICS_TOKEN_STATES.NOT_CONNECTED);
    expect(isAnalyticsTokenUsable(status)).toBe(false);
  });

  it("preserves backward compatibility for legacy payload", () => {
    const status = { has_analytics_token: true };
    expect(analyticsTokenState(status)).toBe(ANALYTICS_TOKEN_STATES.CONNECTED);
    expect(isAnalyticsTokenUsable(status)).toBe(true);
  });

  it("handles explicit connected status", () => {
    const status = { has_analytics_token: true, status: "connected" };
    expect(analyticsTokenState(status)).toBe(ANALYTICS_TOKEN_STATES.CONNECTED);
    expect(isAnalyticsTokenUsable(status)).toBe(true);
  });

  it("handles explicit connected with contradictory valid values", () => {
    expect(analyticsTokenState({ has_analytics_token: true, status: "connected", valid: false })).toBe(ANALYTICS_TOKEN_STATES.INVALID);
    expect(isAnalyticsTokenUsable({ has_analytics_token: true, status: "connected", valid: false })).toBe(false);
    expect(analyticsTokenState({ has_analytics_token: true, status: "connected", valid: null })).toBe(ANALYTICS_TOKEN_STATES.UNVERIFIED);
    expect(isAnalyticsTokenUsable({ has_analytics_token: true, status: "connected", valid: null })).toBe(false);
    expect(analyticsTokenState({ has_analytics_token: true, status: "connected", valid: true })).toBe(ANALYTICS_TOKEN_STATES.CONNECTED);
  });

  it("handles explicit invalid, entitlement, forbidden, unverified, and not_connected", () => {
    expect(analyticsTokenState({ has_analytics_token: true, status: "invalid" })).toBe(ANALYTICS_TOKEN_STATES.INVALID);
    expect(analyticsTokenState({ has_analytics_token: true, status: "entitlement" })).toBe(ANALYTICS_TOKEN_STATES.ENTITLEMENT);
    expect(analyticsTokenState({ has_analytics_token: true, status: "forbidden" })).toBe(ANALYTICS_TOKEN_STATES.FORBIDDEN);
    expect(analyticsTokenState({ has_analytics_token: true, status: "unverified" })).toBe(ANALYTICS_TOKEN_STATES.UNVERIFIED);
    expect(analyticsTokenState({ has_analytics_token: true, status: "not_connected" })).toBe(ANALYTICS_TOKEN_STATES.NOT_CONNECTED);
  });

  it("never treats null status as connected", () => {
    const status = { has_analytics_token: true, status: null };
    expect(analyticsTokenState(status)).toBe(ANALYTICS_TOKEN_STATES.UNVERIFIED);
    expect(isAnalyticsTokenUsable(status)).toBe(false);
  });

  it("never treats empty status as connected", () => {
    const status = { has_analytics_token: true, status: "" };
    expect(analyticsTokenState(status)).toBe(ANALYTICS_TOKEN_STATES.UNVERIFIED);
    expect(isAnalyticsTokenUsable(status)).toBe(false);
  });

  it("never treats unknown status as connected", () => {
    const status = { has_analytics_token: true, status: "bogus" };
    expect(analyticsTokenState(status)).toBe(ANALYTICS_TOKEN_STATES.UNVERIFIED);
    expect(isAnalyticsTokenUsable(status)).toBe(false);
  });

  it("handles contradictory status and valid combinations", () => {
    expect(analyticsTokenState({ has_analytics_token: true, status: "invalid", valid: true })).toBe(ANALYTICS_TOKEN_STATES.INVALID);
    expect(analyticsTokenState({ has_analytics_token: true, status: "unverified", valid: true })).toBe(ANALYTICS_TOKEN_STATES.UNVERIFIED);
    expect(analyticsTokenState({ has_analytics_token: true, status: "not_connected", valid: true })).toBe(ANALYTICS_TOKEN_STATES.NOT_CONNECTED);
    expect(analyticsTokenState({ has_analytics_token: true, status: "entitlement", valid: true })).toBe(ANALYTICS_TOKEN_STATES.ENTITLEMENT);
    expect(analyticsTokenState({ has_analytics_token: true, status: "forbidden", valid: true })).toBe(ANALYTICS_TOKEN_STATES.FORBIDDEN);
    expect(analyticsTokenState({ has_analytics_token: true, status: null, valid: false })).toBe(ANALYTICS_TOKEN_STATES.INVALID);
    expect(analyticsTokenState({ has_analytics_token: true, status: "bogus", valid: false })).toBe(ANALYTICS_TOKEN_STATES.INVALID);
  });

  it("handles legacy absent status with contradictory valid values", () => {
    expect(analyticsTokenState({ has_analytics_token: true, valid: false })).toBe(ANALYTICS_TOKEN_STATES.INVALID);
    expect(analyticsTokenState({ has_analytics_token: true, valid: null })).toBe(ANALYTICS_TOKEN_STATES.UNVERIFIED);
    expect(analyticsTokenState({ has_analytics_token: true, valid: true })).toBe(ANALYTICS_TOKEN_STATES.CONNECTED);
  });
});