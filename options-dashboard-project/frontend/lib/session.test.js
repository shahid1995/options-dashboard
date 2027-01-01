// @vitest-environment jsdom
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { buildSessionHandoffUrl, captureSessionFromUrl, getSessionId } from "./session";

const APP_URL = "https://app.example.test";
const SESSION_ID = "test-session-token";

beforeEach(() => {
  window.localStorage.clear();
  window.history.replaceState(null, "", "/");
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("cross-origin session handoff URL", () => {
  it("places the session fragment on destinations without a fragment", () => {
    expect(buildSessionHandoffUrl(APP_URL, "/dashboard", SESSION_ID)).toBe(
      `${APP_URL}/dashboard#session_id=${SESSION_ID}`
    );
    expect(buildSessionHandoffUrl(APP_URL, "/market?tab=chain", SESSION_ID)).toBe(
      `${APP_URL}/market?tab=chain#session_id=${SESSION_ID}`
    );
  });

  it("places the session token first and preserves an existing destination fragment", () => {
    expect(buildSessionHandoffUrl(APP_URL, "/market?tab=chain#section", SESSION_ID)).toBe(
      `${APP_URL}/market?tab=chain#session_id=${SESSION_ID}#section`
    );
    expect(buildSessionHandoffUrl(APP_URL, "/paper-desk#positions", SESSION_ID)).toBe(
      `${APP_URL}/paper-desk#session_id=${SESSION_ID}#positions`
    );
    expect(
      buildSessionHandoffUrl(
        APP_URL,
        "/market?symbol=NIFTY&tab=chain#overview",
        SESSION_ID
      )
    ).toBe(`${APP_URL}/market?symbol=NIFTY&tab=chain#session_id=${SESSION_ID}#overview`);
  });

  it("falls back to /dashboard for an unsafe return path", () => {
    expect(buildSessionHandoffUrl(APP_URL, "//evil.example", SESSION_ID)).toBe(
      `${APP_URL}/dashboard#session_id=${SESSION_ID}`
    );
  });
});

describe("captureSessionFromUrl fragment scrubbing", () => {
  it("stores the session ID and removes the session token from the URL", () => {
    window.history.replaceState(null, "", "/dashboard#session_id=abc123");

    captureSessionFromUrl();

    expect(getSessionId()).toBe("abc123");
    expect(window.location.pathname).toBe("/dashboard");
    expect(window.location.search).toBe("");
    expect(window.location.hash).toBe("");
  });

  it("preserves query parameters and an existing destination fragment after scrubbing", () => {
    window.history.replaceState(
      null,
      "",
      "/market?tab=chain#session_id=abc123#section"
    );

    captureSessionFromUrl();

    expect(getSessionId()).toBe("abc123");
    expect(window.location.pathname).toBe("/market");
    expect(window.location.search).toBe("?tab=chain");
    expect(window.location.hash).toBe("#section");
    expect(window.location.href).not.toContain("session_id");
  });

  it("restores the destination fragment from a built handoff URL", () => {
    const handoff = buildSessionHandoffUrl(
      "https://app.example.test",
      "/market?symbol=NIFTY&tab=chain#overview",
      SESSION_ID
    );
    const url = new URL(handoff);
    window.history.replaceState(null, "", url.pathname + url.search + url.hash);

    captureSessionFromUrl();

    expect(getSessionId()).toBe(SESSION_ID);
    expect(window.location.pathname).toBe("/market");
    expect(window.location.search).toBe("?symbol=NIFTY&tab=chain");
    expect(window.location.hash).toBe("#overview");
    expect(window.location.href).not.toContain("session_id");
  });

  it("leaves a URL without a session token unchanged", () => {
    window.history.replaceState(null, "", "/paper-desk?tab=orders#positions");

    captureSessionFromUrl();

    expect(getSessionId()).toBeNull();
    expect(window.location.pathname).toBe("/paper-desk");
    expect(window.location.search).toBe("?tab=orders");
    expect(window.location.hash).toBe("#positions");
  });
});
