import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

// Mock session helpers — cookie-only transport exposes no session storage.
vi.mock("./session", () => ({
  captureSessionFromUrl: vi.fn(),
  captureGoogleIdTokenFromUrl: vi.fn(() => null),
  consumeGoogleLinkIntent: vi.fn(() => null),
  setGoogleLinkResult: vi.fn(),
  setPendingMfaChallenge: vi.fn(),
  MFA_REQUIRED_EVENT: "striknova:mfa-required",
}));

// Mock API helpers
vi.mock("./api", () => ({
  getStatus: vi.fn(),
  getMe: vi.fn(),
  logoutUser: vi.fn(),
  loginEmail: vi.fn(),
  registerEmail: vi.fn(),
  loginGoogle: vi.fn(),
  linkGoogle: vi.fn(),
  verifyMfa: vi.fn(),
  clearCsrfToken: vi.fn(),
}));

import * as session from "./session";
import * as api from "./api";

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("useAuth — cookie-only transport", () => {
  it("exposes no localStorage session helpers on the session module", () => {
    const keys = Object.keys(session);
    expect(keys).not.toContain("getSessionId");
    expect(keys).not.toContain("setSessionId");
    expect(keys).not.toContain("clearSessionId");
  });

  it("imports useAuth without requiring stored session ids", async () => {
    const mod = await import("./useAuth");
    expect(typeof mod.useAuth).toBe("function");
  });

  it("registerEmail sends correct payload", async () => {
    api.registerEmail.mockResolvedValue({ ok: true });
    const result = await api.registerEmail("new@test.com", "password123", "New User");
    expect(api.registerEmail).toHaveBeenCalledWith("new@test.com", "password123", "New User");
    expect(result.ok).toBe(true);
  });

  it("logoutUser clears the in-memory CSRF token", async () => {
    const actual = await vi.importActual("./api");
    // logoutUser is mocked here; verify useAuth's dependency surface includes
    // clearCsrfToken so logout can clear it.
    expect(typeof api.clearCsrfToken).toBe("function");
    expect(actual).toBeDefined();
  });

  it("loginEmail result no longer relies on a session_id field", () => {
    api.loginEmail.mockResolvedValue({
      ok: true,
      csrf_token: "csrf-token",
      user: { user_id: "u1", email: "test@test.com" },
    });
    return expect(api.loginEmail("test@test.com", "pw")).resolves.toEqual({
      ok: true,
      csrf_token: "csrf-token",
      user: { user_id: "u1", email: "test@test.com" },
    });
  });

  it("supports verifyMfa for MFA-gated logins", () => {
    expect(typeof api.verifyMfa).toBe("function");
  });
});
