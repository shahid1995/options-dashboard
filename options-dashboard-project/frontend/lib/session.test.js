// @vitest-environment jsdom
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import * as session from "./session";

const setUrl = (path) => {
  window.history.replaceState(null, "", path);
};

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
});

afterEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  setUrl("/");
});

describe("session — cookie-only transport", () => {
  it("does not export localStorage session helpers", () => {
    expect(session.getSessionId).toBeUndefined();
    expect(session.setSessionId).toBeUndefined();
    expect(session.clearSessionId).toBeUndefined();
  });

  it("scrubs a legacy #session_id fragment without storing or returning it", () => {
    setUrl("/dashboard#session_id=legacy-secret");
    const result = session.captureSessionFromUrl();
    expect(result).toBeUndefined();
    expect(window.location.hash).toBe("");
    expect(window.localStorage.length).toBe(0);
    expect(window.location.href).not.toContain("legacy-secret");
  });

  it("classifies reset-password action tokens as reset and scrubs the hash", () => {
    setUrl("/reset-password#token=reset-raw-token");
    const captured = session.captureActionTokenFromUrl();
    expect(captured).toEqual({ token: "reset-raw-token", action: "reset" });
    expect(window.location.hash).toBe("");
  });

  it("classifies verify and claim action tokens", () => {
    setUrl("/verify-email#token=verify-token");
    expect(session.captureActionTokenFromUrl()).toEqual({
      token: "verify-token",
      action: "verify",
    });
    setUrl("/claim-account#token=claim-token");
    expect(session.captureActionTokenFromUrl()).toEqual({
      token: "claim-token",
      action: "claim",
    });
  });

  it("stores a pending MFA challenge per-tab and consumes it once", () => {
    session.setPendingMfaChallenge({
      challengeToken: "challenge-1",
      redirectPath: "/portfolio",
    });
    expect(session.consumePendingMfaChallenge()).toEqual({
      challengeToken: "challenge-1",
      redirectPath: "/portfolio",
    });
    expect(session.consumePendingMfaChallenge()).toBeNull();
  });

  it("rejects an expired pending MFA challenge", () => {
    window.sessionStorage.setItem(
      "options_dashboard_mfa_challenge",
      JSON.stringify({
        challenge_token: "expired",
        redirect_path: "/dashboard",
        expires_at: Date.now() - 1000,
      })
    );
    expect(session.consumePendingMfaChallenge()).toBeNull();
  });
});
