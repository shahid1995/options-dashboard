// @vitest-environment jsdom
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import * as session from "./session";

const setUrl = (path) => {
  window.history.replaceState(null, "", path);
};

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
});

afterEach(() => {
  vi.useRealTimers();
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

  it("keeps a pending MFA challenge in memory and consumes it once", () => {
    session.setPendingMfaChallenge({
      challengeToken: "challenge-1",
      redirectPath: "/portfolio",
    });
    expect(window.sessionStorage.length).toBe(0);
    expect(window.localStorage.length).toBe(0);
    expect(session.consumePendingMfaChallenge()).toEqual({
      challengeToken: "challenge-1",
      redirectPath: "/portfolio",
    });
    expect(session.consumePendingMfaChallenge()).toBeNull();
  });

  it("rejects an expired pending MFA challenge", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));
    session.setPendingMfaChallenge({
      challengeToken: "expired",
      redirectPath: "/dashboard",
    });
    vi.setSystemTime(new Date("2026-01-01T00:11:00Z"));
    expect(session.consumePendingMfaChallenge()).toBeNull();
  });

  it("allows only same-origin relative redirect paths", () => {
    expect(session.safeRedirectPath("/portfolio")).toBe("/portfolio");
    expect(session.safeRedirectPath("/settings#section")).toBe("/settings#section");
    // Absolute and protocol-relative URLs must fall back to /dashboard.
    expect(session.safeRedirectPath("//evil.com")).toBe("/dashboard");
    expect(session.safeRedirectPath("https://evil.com")).toBe("/dashboard");
    expect(session.safeRedirectPath("/\\evil.com")).toBe("/dashboard");
    expect(session.safeRedirectPath("evil.com")).toBe("/dashboard");
    expect(session.safeRedirectPath("")).toBe("/dashboard");
    expect(session.safeRedirectPath(null)).toBe("/dashboard");
    expect(session.safeRedirectPath(undefined)).toBe("/dashboard");
  });

  it("sanitizes a protocol-relative redirect from a legacy JSON OAuth state", () => {
    const rawState = JSON.stringify({ redirect: "//evil.com" });
    setUrl(`/dashboard#state=${encodeURIComponent(rawState)}&id_token=some-jwt`);
    const result = session.captureGoogleIdTokenFromUrl();
    expect(result.redirectPath).toBe("/dashboard");
    expect(result.state).toBe(rawState);
    expect(window.location.hash).toBe("");
  });

  it("keeps a safe in-app redirect from a legacy JSON OAuth state", () => {
    const state = encodeURIComponent(JSON.stringify({ redirect: "/portfolio" }));
    setUrl(`/dashboard#state=${state}&id_token=some-jwt`);
    const result = session.captureGoogleIdTokenFromUrl();
    expect(result.redirectPath).toBe("/portfolio");
  });
});
