import { describe, it, expect } from "vitest";
import { analyticsTokenState, isAnalyticsTokenUsable, ANALYTICS_TOKEN_STATES } from "./analyticsToken";

describe("analyticsTokenState", () => {
  it("returns not connected for explicit not_connected even with has token", () => {
    const status = { has_analytics_token: true, status: "not_connected" };
    expect(analyticsTokenState(status)).toBe(ANALYTICS_TOKEN_STATES.NOT_CONNECTED);
    expect(isAnalyticsTokenUsable(status)).toBe(false);
  });

  it("preserves backward compatibility for legacy payload", () => {
    const status = { has_analytics_token: true };
    expect(analyticsTokenState(status)).toBe(ANALYTICS_TOKEN_STATES.CONNECTED);
    expect(isAnalyticsTokenUsable(status)).toBe(true);
  });

  it("handles invalid/entitlement/forbidden/unverified", () => {
    expect(analyticsTokenState({ has_analytics_token: true, status: "invalid" })).toBe(ANALYTICS_TOKEN_STATES.INVALID);
    expect(analyticsTokenState({ has_analytics_token: true, status: "entitlement" })).toBe(ANALYTICS_TOKEN_STATES.ENTITLEMENT);
    expect(analyticsTokenState({ has_analytics_token: true, status: "forbidden" })).toBe(ANALYTICS_TOKEN_STATES.FORBIDDEN);
    expect(analyticsTokenState({ has_analytics_token: true, status: "unverified" })).toBe(ANALYTICS_TOKEN_STATES.UNVERIFIED);
  });

  it("does not treat contradictory payload as connected", () => {
    const status = { has_analytics_token: true, status: "bogus", valid: true };
    expect(analyticsTokenState(status)).toBe(ANALYTICS_TOKEN_STATES.NOT_CONNECTED);
  });
});