// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { JSDOM } from "jsdom";
import { createMounter, click, typeInto, stubMatchMedia } from "@/test/appTestUtils";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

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

import SettingsPage, { AnalyticsTokenSection } from "./page";
import { useAuth } from "@/lib/useAuth";
import { getAnalyticsTokenStatus, connectAnalyticsToken, removeAnalyticsToken } from "@/lib/api";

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
      sessionError: "Could not reach the server. Check your connection and try again.",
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

  it("keeps the sign-in form visible and shows the login error inside it when authError is set", () => {
    useAuth.mockReturnValue({
      user: null,
      loading: false,
      isLoggedIn: false,
      sessionError: null,
      authError: "Invalid credentials",
      error: null,
      accountInactive: false,
      refresh: vi.fn(),
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
    });
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Email address");
    expect(html).toContain("Password");
    expect(html).toContain("Sign In");
    expect(html).toContain("Invalid credentials");
    expect(html).not.toContain("Could not check your session");
  });

  it("keeps the registration form visible and shows the registration error inside it when authError is set", () => {
    useAuth.mockReturnValue({
      user: null,
      loading: false,
      isLoggedIn: false,
      sessionError: null,
      authError: "Email already registered",
      error: null,
      accountInactive: false,
      refresh: vi.fn(),
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
    });
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Email address");
    expect(html).toContain("Password");
    expect(html).toContain("Email already registered");
    expect(html).not.toContain("Could not check your session");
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

  it("shows a logout error notice without turning it into a session-check or login error", () => {
    useAuth.mockReturnValue({
      ...loggedIn,
      sessionError: null,
      authError: null,
      logoutError: "Sign-out failed.",
      accountInactive: false,
      refresh: vi.fn(),
    });
    const html = renderToStaticMarkup(React.createElement(SettingsPage));
    expect(html).toContain("Sign-out failed.");
    expect(html).not.toContain("Could not check your session");
    expect(html).not.toContain("Invalid credentials");
  });

  it("shows a visible retry warning while keeping account content when a signed-in refresh fails", () => {
    const refresh = vi.fn();
    useAuth.mockReturnValue({
      ...loggedIn,
      sessionError: "Could not reach the server. Check your connection and try again.",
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

describe("SettingsPage — failed login interaction", () => {
  let harness;
  beforeEach(() => {
    vi.clearAllMocks();
    stubMatchMedia(false);
    const login = vi.fn().mockRejectedValue(new Error("Invalid credentials"));
    const register = vi.fn();
    useAuth.mockReturnValue({
      user: null,
      loading: false,
      isLoggedIn: false,
      sessionError: null,
      authError: null,
      error: null,
      accountInactive: false,
      refresh: vi.fn(),
      login,
      register,
      logout: vi.fn(),
    });
    harness = createMounter(SettingsPage);
  });
  afterEach(() => {
    harness?.unmountAll();
    harness = null;
    document.body.innerHTML = "";
  });

  it("keeps the sign-in form visible, preserves the entered email, and shows the error after a failed login", async () => {
    const { container } = harness.mount();
    await harness.flush();

    const emailInput = container.querySelector('input[type="email"]');
    const passwordInput = container.querySelector('input[type="password"]');
    typeInto(emailInput, "user@example.com");
    typeInto(passwordInput, "wrongpass");

    const submit = container.querySelector('button[type="submit"]');
    click(submit);
    await harness.flush();

    expect(container.querySelector("form")).toBeTruthy();
    expect(container.querySelector('input[type="email"]')).toBeTruthy();
    expect(container.querySelector('input[type="password"]')).toBeTruthy();
    expect(container.textContent).toContain("Sign In");
    expect(emailInput.value).toBe("user@example.com");
    expect(container.textContent).toContain("Invalid credentials");
  });
});

describe("SettingsPage — failed registration interaction", () => {
  let harness;
  beforeEach(() => {
    vi.clearAllMocks();
    stubMatchMedia(false);
    const login = vi.fn();
    const register = vi.fn().mockRejectedValue(new Error("Email already registered"));
    useAuth.mockReturnValue({
      user: null,
      loading: false,
      isLoggedIn: false,
      sessionError: null,
      authError: null,
      error: null,
      accountInactive: false,
      refresh: vi.fn(),
      login,
      register,
      logout: vi.fn(),
    });
    harness = createMounter(SettingsPage);
  });
  afterEach(() => {
    harness?.unmountAll();
    harness = null;
    document.body.innerHTML = "";
  });

  it("keeps the registration form visible, preserves entered values, and shows the error after a failed registration", async () => {
    const { container } = harness.mount();
    await harness.flush();

    const createTab = [...container.querySelectorAll("button")].find(
      (b) => b.textContent === "Create Account"
    );
    click(createTab);
    await harness.flush();

    const displayNameInput = container.querySelector('input[type="text"]');
    const emailInput = container.querySelector('input[type="email"]');
    const passwordInput = container.querySelector('input[type="password"]');
    typeInto(displayNameInput, "Test User");
    typeInto(emailInput, "new@example.com");
    typeInto(passwordInput, "password123");

    const submit = container.querySelector('button[type="submit"]');
    click(submit);
    await harness.flush();

    expect(container.querySelector("form")).toBeTruthy();
    expect(container.querySelector('input[type="email"]')).toBeTruthy();
    expect(container.querySelector('input[type="password"]')).toBeTruthy();
    expect(container.textContent).toContain("Create Account");
    expect(displayNameInput.value).toBe("Test User");
    expect(emailInput.value).toBe("new@example.com");
    expect(container.textContent).toContain("Email already registered");
  });
});

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function findButtonWithText(container, text) {
  return [...container.querySelectorAll("button")].find((b) => b.textContent.trim().includes(text));
}

describe("AnalyticsTokenSection — status and mutation coordination", () => {
  let harness;

  beforeEach(() => {
    vi.clearAllMocks();
    harness = createMounter(AnalyticsTokenSection);
  });

  afterEach(() => {
    harness?.unmountAll();
    harness = null;
    document.body.innerHTML = "";
  });

  async function mountWithProviderError(status, message) {
    getAnalyticsTokenStatus.mockResolvedValueOnce({
      has_analytics_token: true,
      valid: false,
      status,
      message,
    });
    const { container } = harness.mount();
    await harness.flush();
    return container;
  }

  it("loads the token status under React Strict Mode effect replay", async () => {
    const strictHarness = createMounter(function StrictAnalyticsTokenSection() {
      return React.createElement(React.StrictMode, null, React.createElement(AnalyticsTokenSection));
    });
    const first = deferred();
    getAnalyticsTokenStatus
      .mockImplementationOnce(() => first.promise)
      .mockResolvedValue({ has_analytics_token: true });
    const { container } = strictHarness.mount();
    await strictHarness.flush();

    // Strict Mode replays setup -> cleanup -> setup. The replayed setup must
    // restore the mounted ref so the latest response is accepted.
    expect(getAnalyticsTokenStatus).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("CONNECTED");
    expect(container.textContent).not.toContain("CHECKING");
    expect(findButtonWithText(container, "Remove Analytics Token")).toBeTruthy();

    first.resolve({ has_analytics_token: false });
    await strictHarness.flush();
    expect(container.textContent).toContain("CONNECTED");
    strictHarness.unmountAll();
  });

  it("stores a token without holding mutation loading on the status refresh", async () => {
    const refresh = deferred();
    getAnalyticsTokenStatus
      .mockResolvedValueOnce({ has_analytics_token: false })
      .mockImplementationOnce(() => refresh.promise);
    connectAnalyticsToken.mockResolvedValue({ ok: true, has_analytics_token: true, valid: true, status: "connected" });
    const { container } = harness.mount();
    await harness.flush();
    expect(container.textContent).toContain("NOT CONNECTED");

    typeInto(container.querySelector('input[type="password"]'), "token-secret-value");
    click(container.querySelector('button[type="submit"]'));
    await harness.flush();

    expect(connectAnalyticsToken).toHaveBeenCalledWith("token-secret-value");
    expect(container.textContent).toContain("CONNECTED");
    expect(container.textContent).toContain("Analytics Token stored successfully.");
    expect(container.querySelector('input[type="password"]')).toBeNull();
    expect(container.textContent).not.toContain("token-secret-value");
    expect(container.textContent).not.toContain("CHECKING");

    // The mutation's loading state must settle before the background status
    // read resolves. The Remove control is enabled only after finally runs,
    // so an implementation that awaited checkStatus() would leave it disabled.
    const remove = findButtonWithText(container, "Remove Analytics Token");
    expect(remove).toBeTruthy();
    expect(remove.disabled).toBe(false);
    expect(container.textContent).not.toContain("Removing…");
    expect(getAnalyticsTokenStatus).toHaveBeenCalledTimes(2);
    let refreshSettled = false;
    refresh.promise.then(() => { refreshSettled = true; });
    expect(refreshSettled).toBe(false);

    refresh.resolve({ has_analytics_token: true });
    await harness.flush();
    expect(container.textContent).toContain("CONNECTED");
  });

  it("restores the accurate status after a failed save while the initial read is pending", async () => {
    const initial = deferred();
    const refresh = deferred();
    getAnalyticsTokenStatus
      .mockImplementationOnce(() => initial.promise)
      .mockImplementationOnce(() => refresh.promise);
    connectAnalyticsToken.mockRejectedValue({
      response: { data: { detail: "token storage failed" } },
      message: "token storage failed",
    });
    const { container } = harness.mount();
    await harness.flush();
    expect(container.textContent).toContain("CHECKING");

    typeInto(container.querySelector('input[type="password"]'), "token-secret-value");
    click(container.querySelector('button[type="submit"]'));
    await harness.flush();

    expect(container.textContent).toContain("token storage failed");
    expect(getAnalyticsTokenStatus).toHaveBeenCalledTimes(2);

    refresh.resolve({ has_analytics_token: true });
    await harness.flush();
    expect(container.textContent).toContain("CONNECTED");
    expect(container.textContent).not.toContain("CHECKING");
    expect(findButtonWithText(container, "Remove Analytics Token")).toBeTruthy();

    // The invalidated initial response must not clear the refreshed status.
    initial.resolve({ has_analytics_token: false });
    await harness.flush();
    expect(container.textContent).toContain("CONNECTED");
    expect(findButtonWithText(container, "Remove Analytics Token")).toBeTruthy();
  });

  it("removes a stored token and shows the confirmed disconnected state", async () => {
    getAnalyticsTokenStatus
      .mockResolvedValueOnce({ has_analytics_token: true })
      .mockResolvedValue({ has_analytics_token: false });
    removeAnalyticsToken.mockResolvedValue({ ok: true });
    const { container } = harness.mount();
    await harness.flush();
    expect(container.textContent).toContain("CONNECTED");

    click(findButtonWithText(container, "Remove Analytics Token"));
    await harness.flush();

    expect(removeAnalyticsToken).toHaveBeenCalled();
    expect(container.textContent).toContain("NOT CONNECTED");
    expect(container.textContent).toContain("Analytics Token removed.");
    expect(container.textContent).not.toContain("Remove Analytics Token");
  });

  it("shows an invalid token rejected by Upstox with a replace flow", async () => {
    getAnalyticsTokenStatus.mockResolvedValueOnce({
      has_analytics_token: true,
      valid: false,
      status: "invalid",
      message: "Upstox rejected this Analytics Token as invalid or expired.",
    });
    connectAnalyticsToken.mockResolvedValue({ ok: true, valid: true, status: "connected", has_analytics_token: true });
    getAnalyticsTokenStatus.mockResolvedValue({ has_analytics_token: true, valid: true, status: "connected" });
    const { container } = harness.mount();
    await harness.flush();

    expect(container.textContent).toContain("INVALID");
    expect(container.textContent).toContain("Upstox rejected this Analytics Token as invalid or expired.");
    const replace = findButtonWithText(container, "Replace Analytics Token");
    expect(replace).toBeTruthy();
    expect(findButtonWithText(container, "Remove Analytics Token")).toBeTruthy();

    typeInto(container.querySelector('input[type="password"]'), "new-valid-token");
    click(replace);
    await harness.flush();

    expect(connectAnalyticsToken).toHaveBeenCalledWith("new-valid-token");
    expect(container.textContent).toContain("CONNECTED");
  });

  it("shows an unverified state when Upstox validity cannot be confirmed", async () => {
    getAnalyticsTokenStatus.mockResolvedValueOnce({
      has_analytics_token: true,
      valid: null,
      status: "unverified",
      message: "Could not verify the Analytics Token with Upstox. Try again.",
    });
    const { container } = harness.mount();
    await harness.flush();

    expect(container.textContent).toContain("UNVERIFIED");
    expect(container.textContent).toContain("Could not verify the Analytics Token with Upstox. Try again.");
    expect(findButtonWithText(container, "Remove Analytics Token")).toBeTruthy();
    expect(findButtonWithText(container, "Replace Analytics Token")).toBeFalsy();
  });

  it("shows a removal failure while the token remains unverified", async () => {
    const unverified = {
      has_analytics_token: true,
      valid: null,
      status: "unverified",
      connection_id: "conn-unverified",
      message: "Could not verify the Analytics Token with Upstox. Try again.",
    };
    getAnalyticsTokenStatus
      .mockResolvedValueOnce(unverified)
      .mockResolvedValue(unverified);
    removeAnalyticsToken.mockRejectedValue({
      response: { data: { detail: "Could not remove Analytics Token." } },
      message: "Could not remove Analytics Token.",
    });
    const { container } = harness.mount();
    await harness.flush();
    expect(container.textContent).toContain("UNVERIFIED");

    click(findButtonWithText(container, "Remove Analytics Token"));
    await harness.flush();

    expect(removeAnalyticsToken).toHaveBeenCalledWith("UPSTOX", "conn-unverified");
    expect(container.textContent).toContain("UNVERIFIED");
    expect(container.textContent).toContain("Could not remove Analytics Token.");
  });

  it("shows a distinct provider entitlement error instead of invalid credentials", async () => {
    const container = await mountWithProviderError(
      "entitlement",
      "Upstox refused market-data access because the account does not have the required Upstox Plus plan entitlement."
    );

    expect(container.textContent).toContain("NO ACCESS");
    expect(container.textContent).toContain("Upstox Plus plan entitlement");
    expect(container.textContent).not.toContain("INVALID");
    expect(findButtonWithText(container, "Replace Analytics Token")).toBeTruthy();
  });

  it("shows a generic forbidden error without claiming an entitlement restriction", async () => {
    const container = await mountWithProviderError(
      "forbidden",
      "Upstox refused market-data access for this token (HTTP 403 forbidden). Check the token and app permissions."
    );

    expect(container.textContent).toContain("ACCESS DENIED");
    expect(container.textContent).toContain("HTTP 403 forbidden");
    expect(container.textContent).not.toContain("NO ACCESS");
    expect(container.textContent).not.toContain("INVALID");
    expect(findButtonWithText(container, "Replace Analytics Token")).toBeTruthy();
  });

  it("keeps the latest status when overlapping status responses resolve out of order", async () => {
    const first = deferred();
    const second = deferred();
    getAnalyticsTokenStatus
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise);
    connectAnalyticsToken.mockResolvedValue({ ok: true, has_analytics_token: true, valid: true, status: "connected" });
    const { container } = harness.mount();
    await harness.flush();

    typeInto(container.querySelector('input[type="password"]'), "token-secret-value");
    click(container.querySelector('button[type="submit"]'));
    await harness.flush();
    expect(getAnalyticsTokenStatus).toHaveBeenCalledTimes(2);

    second.resolve({ has_analytics_token: true });
    await harness.flush();
    expect(container.textContent).toContain("CONNECTED");

    first.resolve({ has_analytics_token: false });
    await harness.flush();
    expect(container.textContent).toContain("CONNECTED");
  });

  it("shows a status error with a working retry instead of remaining at CHECKING", async () => {
    getAnalyticsTokenStatus
      .mockRejectedValueOnce(new Error("status endpoint down"))
      .mockResolvedValueOnce({ has_analytics_token: true });
    const { container } = harness.mount();
    await harness.flush();

    expect(container.textContent).toContain("status endpoint down");
    expect(container.textContent).toContain("STATUS UNAVAILABLE");
    const retry = findButtonWithText(container, "Retry");
    expect(retry).toBeTruthy();

    click(retry);
    await harness.flush();

    expect(getAnalyticsTokenStatus).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("CONNECTED");
    expect(container.textContent).not.toContain("status endpoint down");
  });

  it("does not update state after unmounting during a pending status request", async () => {
    const pending = deferred();
    getAnalyticsTokenStatus.mockImplementationOnce(() => pending.promise);
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const { container } = harness.mount();
    await harness.flush();
    expect(container.textContent).toContain("CHECKING");

    harness.unmountAll();
    pending.resolve({ has_analytics_token: true });
    await Promise.resolve();
    await Promise.resolve();

    expect(errorSpy).not.toHaveBeenCalled();
    errorSpy.mockRestore();
  });
});
