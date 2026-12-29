import { vi } from "vitest";

/** Cookie-only browser storage mock: no session ID is stored locally. */
export function cookieSessionMock() {
  return {
    getSessionId: vi.fn(() => null),
    setSessionId: vi.fn(),
    clearSessionId: vi.fn(),
    captureSessionFromUrl: vi.fn(),
    captureGoogleIdTokenFromUrl: vi.fn(() => null),
  };
}

/** Base API mock used by the cookie-session authentication tests. */
export function authApiMock(extra = {}) {
  return {
    getStatus: vi.fn(),
    getMe: vi.fn(),
    logoutUser: vi.fn(),
    loginEmail: vi.fn(),
    registerEmail: vi.fn(),
    loginGoogle: vi.fn(),
    ...extra,
  };
}
