// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

vi.mock("@/lib/useAuth", () => ({
  useAuth: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  loginUrl: () => "http://localhost:8000/auth/login",
  connectBroker: vi.fn(),
  startBrokerConnect: vi.fn(),
  connectAnalyticsToken: vi.fn(),
  getAnalyticsTokenStatus: vi.fn(),
  removeAnalyticsToken: vi.fn(),
  getGoogleState: vi.fn(),
  resendVerification: vi.fn(),
  requestClaim: vi.fn(),
  stepUp: vi.fn(),
  getMfaStatus: vi.fn(),
  enrollMfa: vi.fn(),
  enableMfa: vi.fn(),
  disableMfa: vi.fn(),
  regenerateRecoveryCodes: vi.fn(),
}));

vi.mock("@/lib/session", () => ({
  consumeGoogleLinkResult: vi.fn(() => null),
  setGoogleLinkIntent: vi.fn(),
  setPendingMfaChallenge: vi.fn(),
  MFA_REQUIRED_EVENT: "striknova:mfa-required",
}));

import SettingsPage from "./page";
import { useAuth } from "@/lib/useAuth";
import {
  connectBroker,
  connectAnalyticsToken,
  getAnalyticsTokenStatus,
  getMfaStatus,
  stepUp,
  enrollMfa,
  enableMfa,
  disableMfa,
} from "@/lib/api";

let mounted = [];

beforeEach(() => {
  vi.resetAllMocks();
  mounted = [];
  useAuth.mockReturnValue({
    user: {
      user_id: "user-123",
      email: "test@example.com",
      display_name: "Test User",
      status: "active",
      identity_source: "email",
      last_login_at: "2026-08-29T10:00:00Z",
    },
    loading: false,
    isLoggedIn: true,
    login: vi.fn(),
    register: vi.fn(),
    logout: vi.fn(),
  });
  getAnalyticsTokenStatus.mockResolvedValue({ has_analytics_token: false, broker: "UPSTOX" });
  getMfaStatus.mockResolvedValue({ enabled: false });
});

afterEach(() => {
  mounted.forEach(({ root }) => act(() => root.unmount()));
  mounted = [];
  document.body.innerHTML = "";
});

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function renderPage() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(React.createElement(SettingsPage));
  });
  await flush();
  mounted.push({ container, root });
  return container;
}

function setInput(el, value) {
  expect(el, "expected input to exist").toBeTruthy();
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype,
    "value"
  ).set;
  act(() => {
    setter.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function buttonByText(root, text) {
  return Array.from(root.querySelectorAll("button")).find(
    (b) => b.textContent.trim() === text
  );
}

async function submitForm(form) {
  expect(form, "expected form to exist").toBeTruthy();
  act(() => {
    form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await flush();
}

async function clickButton(button) {
  expect(button, "expected button to exist").toBeTruthy();
  act(() => {
    button.click();
  });
  await flush();
}

describe("SettingsPage — step-up flows", () => {
  it("requires step-up before storing broker credentials and sends the proof as a header token", async () => {
    stepUp.mockResolvedValue({
      ok: true,
      step_up_token: "proof-broker-credentials",
      purpose: "broker_credentials",
      expires_in: 300,
    });
    connectBroker.mockResolvedValue({ ok: true, status: "pending", connection_id: 1 });
    const container = await renderPage();

    setInput(container.querySelector('input[placeholder="API Key"]'), "key-123");
    setInput(container.querySelector('input[placeholder="API Secret"]'), "secret-456");

    const brokerForm = container.querySelector('input[placeholder="API Key"]').closest("form");
    await submitForm(brokerForm);

    // No broker call until the user confirms identity.
    expect(connectBroker).not.toHaveBeenCalled();
    expect(stepUp).not.toHaveBeenCalled();
    let panel = container.querySelector('[data-testid="step-up-panel"]');
    expect(panel).toBeTruthy();
    expect(panel.textContent).toContain("SINGLE-USE CONFIRMATION");

    setInput(panel.querySelector('input[aria-label="Current password"]'), "my-password");
    await submitForm(panel.querySelector("form"));

    expect(stepUp).toHaveBeenCalledWith("broker_credentials", { password: "my-password" });
    expect(connectBroker).toHaveBeenCalledWith(
      "UPSTOX",
      "key-123",
      "secret-456",
      undefined,
      undefined,
      "proof-broker-credentials"
    );
    panel = container.querySelector('[data-testid="step-up-panel"]');
    expect(panel).toBeNull();
    expect(container.textContent).toContain("Credentials stored");
  });

  it("shows the server error and does not run the action when step-up fails", async () => {
    stepUp.mockRejectedValue({
      response: { data: { detail: "Re-authentication failed" } },
    });
    connectBroker.mockResolvedValue({ ok: true, status: "pending" });
    const container = await renderPage();

    setInput(container.querySelector('input[placeholder="API Key"]'), "key-123");
    setInput(container.querySelector('input[placeholder="API Secret"]'), "secret-456");
    await submitForm(container.querySelector('input[placeholder="API Key"]').closest("form"));

    const panel = container.querySelector('[data-testid="step-up-panel"]');
    setInput(panel.querySelector('input[aria-label="Current password"]'), "wrong-password");
    await submitForm(panel.querySelector("form"));

    expect(stepUp).toHaveBeenCalledWith("broker_credentials", { password: "wrong-password" });
    expect(connectBroker).not.toHaveBeenCalled();
    expect(container.textContent).toContain("Re-authentication failed");
    expect(container.querySelector('[data-testid="step-up-panel"]')).toBeTruthy();
  });

  it("unlocks the action when step-up fails and clears sensitive input on close", async () => {
    stepUp.mockRejectedValue({
      response: { data: { detail: "Re-authentication failed" } },
    });
    const container = await renderPage();

    setInput(container.querySelector('input[placeholder="API Key"]'), "key-123");
    setInput(container.querySelector('input[placeholder="API Secret"]'), "secret-456");
    await submitForm(container.querySelector('input[placeholder="API Key"]').closest("form"));

    let panel = container.querySelector('[data-testid="step-up-panel"]');
    setInput(panel.querySelector('input[aria-label="Current password"]'), "wrong-password");
    await submitForm(panel.querySelector("form"));

    const storeButton = buttonByText(container, "Store Credentials");
    expect(storeButton.disabled).toBe(false);
    await clickButton(buttonByText(container, "Cancel"));
    expect(container.querySelector('[data-testid="step-up-panel"]')).toBeNull();

    // Reopening the panel must not retain the previously typed password.
    await submitForm(container.querySelector('input[placeholder="API Key"]').closest("form"));
    panel = container.querySelector('[data-testid="step-up-panel"]');
    expect(panel.querySelector('input[aria-label="Current password"]').value).toBe("");
  });

  it("unlocks the action when the step-up panel is cancelled", async () => {
    const container = await renderPage();

    setInput(container.querySelector('input[placeholder="API Key"]'), "key-123");
    setInput(container.querySelector('input[placeholder="API Secret"]'), "secret-456");
    await submitForm(container.querySelector('input[placeholder="API Key"]').closest("form"));

    expect(container.querySelector('[data-testid="step-up-panel"]')).toBeTruthy();
    await clickButton(buttonByText(container, "Cancel"));

    expect(container.querySelector('[data-testid="step-up-panel"]')).toBeNull();
    expect(buttonByText(container, "Store Credentials").disabled).toBe(false);
    expect(buttonByText(container, "Connect via OAuth →").disabled).toBe(false);
    expect(stepUp).not.toHaveBeenCalled();
    expect(connectBroker).not.toHaveBeenCalled();
  });

  it("does not require 15 characters to sign in with a legacy password", async () => {
    useAuth.mockReturnValue({
      user: null,
      loading: false,
      isLoggedIn: false,
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
    });
    const container = await renderPage();
    const loginPassword = container.querySelector('input[placeholder="Password"]');
    expect(loginPassword).toBeTruthy();
    expect(loginPassword.getAttribute("minlength")).toBeNull();

    await clickButton(buttonByText(container, "Create Account"));
    const registerPassword = container.querySelector('input[placeholder="Min. 15 characters"]');
    expect(registerPassword).toBeTruthy();
    expect(registerPassword.getAttribute("minlength")).toBe("15");
  });

  it("requires password AND second factor to disable MFA", async () => {
    getMfaStatus.mockResolvedValue({ enabled: true });
    stepUp.mockResolvedValue({
      ok: true,
      step_up_token: "proof-mfa-disable",
      purpose: "mfa_disable",
      expires_in: 300,
    });
    disableMfa.mockResolvedValue({ ok: true, enabled: false });
    const container = await renderPage();

    expect(container.textContent).toContain("ENABLED");
    await clickButton(buttonByText(container, "Disable MFA"));

    const panel = container.querySelector('[data-testid="step-up-panel"]');
    expect(panel).toBeTruthy();
    expect(panel.querySelector('input[aria-label="Current password"]')).toBeTruthy();
    expect(panel.querySelector('input[aria-label="Authenticator code"]')).toBeTruthy();

    setInput(panel.querySelector('input[aria-label="Current password"]'), "my-password");
    setInput(panel.querySelector('input[aria-label="Authenticator code"]'), "123456");
    await submitForm(panel.querySelector("form"));

    expect(stepUp).toHaveBeenCalledWith("mfa_disable", {
      password: "my-password",
      code: "123456",
    });
    expect(disableMfa).toHaveBeenCalledWith({}, "proof-mfa-disable");
    expect(container.querySelector('[data-testid="step-up-panel"]')).toBeNull();
    expect(container.textContent).toContain("DISABLED");
    expect(container.textContent).toContain("Set Up Authenticator");
  });

  it("enrolls MFA in two step-up stages and shows recovery codes only once", async () => {
    stepUp
      .mockResolvedValueOnce({
        ok: true,
        step_up_token: "proof-mfa-enroll",
        purpose: "mfa_enroll",
        expires_in: 300,
      })
      .mockResolvedValueOnce({
        ok: true,
        step_up_token: "proof-mfa-enable",
        purpose: "mfa_enable",
        expires_in: 300,
      });
    enrollMfa.mockResolvedValue({
      ok: true,
      secret: "JBSWY3DPEHPK3PXP",
      otpauth_uri: "otpauth://totp/StrikeNova:test@example.com?secret=JBSWY3DPEHPK3PXP",
    });
    enableMfa.mockResolvedValue({
      ok: true,
      enabled: true,
      recovery_codes: ["AAAA-BBBB-CCCC-DDDD", "EEEE-FFFF-0000-1111"],
    });
    const container = await renderPage();

    await clickButton(buttonByText(container, "Set Up Authenticator"));
    let panel = container.querySelector('[data-testid="step-up-panel"]');
    expect(panel).toBeTruthy();
    setInput(panel.querySelector('input[aria-label="Current password"]'), "my-password");
    await submitForm(panel.querySelector("form"));

    expect(stepUp).toHaveBeenCalledWith("mfa_enroll", { password: "my-password" });
    expect(enrollMfa).toHaveBeenCalledWith("proof-mfa-enroll");
    expect(container.querySelector('[data-testid="totp-secret"]').textContent).toBe(
      "JBSWY3DPEHPK3PXP"
    );

    setInput(container.querySelector('input[aria-label="Authenticator code"]'), "654321");
    await submitForm(
      container.querySelector('input[aria-label="Authenticator code"]').closest("form")
    );

    // Enabling MFA re-authenticates immediately before the change.
    panel = container.querySelector('[data-testid="step-up-panel"]');
    expect(panel).toBeTruthy();
    expect(enableMfa).not.toHaveBeenCalled();
    setInput(panel.querySelector('input[aria-label="Current password"]'), "my-password");
    await submitForm(panel.querySelector("form"));

    expect(stepUp).toHaveBeenLastCalledWith("mfa_enable", { password: "my-password" });
    expect(enableMfa).toHaveBeenCalledWith("654321", "proof-mfa-enable");
    expect(container.textContent).toContain("ENABLED");
    const codes = container.querySelector('[data-testid="recovery-codes"]');
    expect(codes).toBeTruthy();
    expect(codes.textContent).toContain("AAAA-BBBB-CCCC-DDDD");
    expect(codes.textContent).toContain("EEEE-FFFF-0000-1111");

    await clickButton(buttonByText(container, "I have saved these codes"));
    expect(container.querySelector('[data-testid="recovery-codes"]')).toBeNull();
    expect(container.textContent).not.toContain("AAAA-BBBB-CCCC-DDDD");
  });

  it("protects analytics token storage with an analytics_token step-up", async () => {
    stepUp.mockResolvedValue({
      ok: true,
      step_up_token: "proof-analytics",
      purpose: "analytics_token",
      expires_in: 300,
    });
    connectAnalyticsToken.mockResolvedValue({ ok: true, broker: "UPSTOX" });
    const container = await renderPage();

    setInput(container.querySelector('input[placeholder="Analytics Token"]'), "analytics-secret");
    await submitForm(
      container.querySelector('input[placeholder="Analytics Token"]').closest("form")
    );

    const panel = container.querySelector('[data-testid="step-up-panel"]');
    expect(panel).toBeTruthy();
    setInput(panel.querySelector('input[aria-label="Current password"]'), "my-password");
    await submitForm(panel.querySelector("form"));

    expect(stepUp).toHaveBeenCalledWith("analytics_token", { password: "my-password" });
    expect(connectAnalyticsToken).toHaveBeenCalledWith(
      "analytics-secret",
      "UPSTOX",
      "proof-analytics"
    );
    expect(container.textContent).toContain("Analytics Token stored successfully.");
  });
});
