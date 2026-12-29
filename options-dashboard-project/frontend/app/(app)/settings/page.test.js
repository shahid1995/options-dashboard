import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { JSDOM } from "jsdom";

// Mock the useAuth hook and API modules
vi.mock("@/lib/useAuth", () => ({
  useAuth: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  loginUrl: () => "http://localhost:8000/auth/login",
  connectBroker: vi.fn(),
  connectAnalyticsToken: vi.fn(),
  getAnalyticsTokenStatus: vi.fn(),
  removeAnalyticsToken: vi.fn(),
}));

import SettingsPage from "./page";
import { useAuth } from "@/lib/useAuth";

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("SettingsPage — loading state", () => {
  it("shows loading message when auth is loading", () => {
    useAuth.mockReturnValue({
      user: null,
      loading: true,
      isLoggedIn: false,
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
    });
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Checking authentication");
  });
});

describe("SettingsPage — logged out state (polished auth card)", () => {
  const loggedOut = {
    user: null,
    loading: false,
    isLoggedIn: false,
    login: vi.fn(),
    register: vi.fn(),
    logout: vi.fn(),
  };

  beforeEach(() => {
    useAuth.mockReturnValue(loggedOut);
  });

  it("shows StrikeNova branding at the top", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("OD");
    expect(html).toContain("Options Dashboard");
    expect(html).toContain("NSE");
    expect(html).toContain("BSE INDEX OPTIONS");
  });

  it("shows Sign In / Create Account toggle tabs", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Sign In");
    expect(html).toContain("Create Account");
  });

  it("shows email and password inputs", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Email address");
    expect(html).toContain("Password");
  });

  it("shows 'or connect with' divider and Upstox OAuth button", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("or connect with");
    expect(html).toContain("Connect with Upstox");
  });

  it("does not show account, broker, or analytics sections when logged out", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).not.toContain("Broker Connection");
    expect(html).not.toContain("Analytics Token");
    expect(html).not.toContain("Sign Out");
  });
});

describe("SettingsPage — auth check unavailable", () => {
  it("shows a retry state instead of the sign-in form when the session check fails", () => {
    useAuth.mockReturnValue({
      user: null,
      loading: false,
      isLoggedIn: false,
      error: "Could not reach the server. Check your connection and try again.",
      refresh: vi.fn(),
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
    });
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Could not check your session");
    expect(html).toContain("Could not reach the server");
    expect(html).toContain("Retry");
    expect(html).not.toContain("Create Account");
  });

  it("shows a distinct inactive-account state instead of the sign-in form or generic error", () => {
    useAuth.mockReturnValue({
      user: null,
      loading: false,
      isLoggedIn: false,
      error: "StrikeNova account is not active",
      accountInactive: true,
      refresh: vi.fn(),
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
    });
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Your account is not active");
    expect(html).toContain("Protected pages are unavailable");
    expect(html).toContain("Retry");
    expect(html).not.toContain("Could not check your session");
    expect(html).not.toContain("Create Account");
    expect(html).not.toContain("Broker Connection");
  });
});

describe("SettingsPage — logged in state (polished sections)", () => {
  const mockUser = {
    user_id: "user-123",
    email: "test@example.com",
    display_name: "Test User",
    status: "active",
    identity_source: "email",
    last_login_at: "2026-08-29T10:00:00Z",
  };

  const loggedIn = {
    user: mockUser,
    loading: false,
    isLoggedIn: true,
    login: vi.fn(),
    register: vi.fn(),
    logout: vi.fn(),
  };

  beforeEach(() => {
    useAuth.mockReturnValue(loggedIn);
  });

  it("shows Account section with user identity", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Account");
    expect(html).toContain("test@example.com");
    expect(html).toContain("Test User");
    expect(html).toContain("user-123");
    expect(html).toContain("ACTIVE");
    expect(html).toContain("EMAIL");
    expect(html).toContain("STATUS");
  });

  it("shows Sign Out button in Account header", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Sign Out");
  });

  it("shows Broker Connection section with Upstox card", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Broker Connection");
    expect(html).toContain("Upstox");
    expect(html).toContain("OAuth connection");
    expect(html).toContain("STATUS UNAVAILABLE");
    expect(html).toContain("API Key");
    expect(html).toContain("API Secret");
    expect(html).toContain("Store Credentials");
    expect(html).toContain("Connect via OAuth");
  });

  it("shows Analytics Token section", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Analytics Token");
    expect(html).toContain("CHECKING");
    expect(html).toContain("Analytics Token");
  });

  it("never exposes tokens or credentials in rendered HTML", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).not.toContain("access_token");
    expect(html).not.toContain("client_secret");
    expect(html).not.toContain("refresh_token");
    expect(html).not.toContain("broker_token");
  });

  it("does not show login form when logged in", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).not.toContain("SIGN IN");
    expect(html).not.toContain("or connect with");
  });

  it("shows security footer text", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("SESSION-SCOPED");
    expect(html).toContain("ENCRYPTED AT REST");
    expect(html).toContain("BYOB ARCHITECTURE");
  });

  it("shows a visible retry warning while keeping account content when a signed-in refresh fails", () => {
    const refresh = vi.fn();
    useAuth.mockReturnValue({
      ...loggedIn,
      error: "Could not reach the server. Check your connection and try again.",
      accountInactive: false,
      refresh,
    });
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Could not reach the server");
    expect(html).toContain("Retry");
    expect(html).toContain("test@example.com");
    expect(html).toContain("Broker Connection");
    expect(html).not.toContain("Could not check your session");
  });

  it("hides account and connection sections when the account becomes inactive", () => {
    useAuth.mockReturnValue({
      ...loggedIn,
      error: "StrikeNova account is not active",
      accountInactive: true,
      refresh: vi.fn(),
    });
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Your account is not active");
    expect(html).toContain("Retry");
    expect(html).not.toContain("test@example.com");
    expect(html).not.toContain("Broker Connection");
    expect(html).not.toContain("Analytics Token");
    expect(html).not.toContain("Sign Out");
  });

  it("claims only backend protections that exist on this branch", () => {
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    const { document } = new JSDOM(html).window;
    const profileLabel = [...document.querySelectorAll("div")].find(
      (el) => el.children.length === 0 && el.textContent === "Profile & security"
    );
    const hint = profileLabel?.nextElementSibling?.textContent ?? null;

    expect(hint).toBe(
      "Profile and platform session. Password sign-in and sign-out controls are enforced by the backend; this screen does not bypass or weaken them."
    );
    expect(hint).not.toMatch(/MFA/i);
    expect(hint).not.toMatch(/recovery code/i);
    expect(hint).not.toMatch(/authenticator|two-factor|2FA/i);
    expect(hint).not.toMatch(/active[- ]sessions?/i);
  });
});
