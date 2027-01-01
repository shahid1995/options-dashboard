// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, stubMatchMedia, click, typeInto } from "@/test/appTestUtils";

const h = vi.hoisted(() => ({
  search: "",
  routerReplace: vi.fn(),
}));

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(h.search),
  usePathname: () => "/login",
  useRouter: () => ({ replace: h.routerReplace, push: vi.fn() }),
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(),
  getMe: vi.fn(),
  logoutUser: vi.fn(),
  loginEmail: vi.fn(),
  registerEmail: vi.fn(),
  loginGoogle: vi.fn(),
  loginUrl: () => "http://localhost:8000/auth/login",
}));

vi.mock("@/lib/session", () => ({
  getSessionId: vi.fn(() => null),
  setSessionId: vi.fn(),
  clearSessionId: vi.fn(),
  captureSessionFromUrl: vi.fn(),
  captureGoogleIdTokenFromUrl: vi.fn(() => null),
}));

import LoginPage from "./page";
import * as api from "@/lib/api";
import * as session from "@/lib/session";

let harness = null;

async function flushAuth(target = harness) {
  for (let i = 0; i < 10; i += 1) await target.flush();
}

function findButton(container, text) {
  return [...container.querySelectorAll("button")].find((b) => b.textContent.trim() === text);
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia(false);
  h.search = "";
  h.routerReplace = vi.fn();
  api.getStatus.mockResolvedValue({ logged_in: false });
  api.getMe.mockResolvedValue({ user_id: "user-1", display_name: "Trader" });
  api.loginEmail.mockResolvedValue({
    session_id: "session-1",
    user: { user_id: "user-1", email: "trader@example.com" },
  });
  api.registerEmail.mockResolvedValue({ ok: true });
  api.logoutUser.mockResolvedValue({ ok: true });
  session.getSessionId.mockReturnValue(null);
  session.captureGoogleIdTokenFromUrl.mockReturnValue(null);
});

afterEach(() => {
  harness?.unmountAll();
  harness = null;
  document.body.innerHTML = "";
});

function mountLogin() {
  harness = createMounter(LoginPage);
  return harness.mount();
}

describe("Dedicated /login page", () => {
  it("renders a full-page heading, labeled inputs, submit button, and no app shell", async () => {
    const { container } = mountLogin();
    await flushAuth();

    const heading = container.querySelector("h1");
    expect(heading).not.toBeNull();
    expect(heading.textContent).toContain("Sign in to StrikeNova");
    expect(container.querySelector('label[for="login-email"]')).not.toBeNull();
    expect(container.querySelector('label[for="login-password"]')).not.toBeNull();
    expect(container.querySelector('input#login-email[type="email"]')).not.toBeNull();
    expect(container.querySelector('input#login-password[type="password"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="login-submit"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="app-shell"]')).toBeNull();
  });

  it("shows the expired-session notice and returns to the preserved destination after login", async () => {
    h.search = new URLSearchParams({
      next: "/market?tab=chain&symbol=NIFTY",
      reason: "expired",
    }).toString();

    const { container } = mountLogin();
    await flushAuth();

    expect(container.querySelector('[data-testid="session-expired-notice"]').textContent).toContain(
      "Your session has expired"
    );

    typeInto(container.querySelector("#login-email"), "trader@example.com");
    typeInto(container.querySelector("#login-password"), "secretpass123");
    click(container.querySelector('[data-testid="login-submit"]'));
    await flushAuth();

    expect(api.loginEmail).toHaveBeenCalledWith("trader@example.com", "secretpass123");
    expect(session.setSessionId).toHaveBeenCalledWith("session-1");
    expect(h.routerReplace).toHaveBeenCalledWith("/market?tab=chain&symbol=NIFTY");
  });

  it("keeps the user on /login with an invalid-credentials message after a failed login", async () => {
    h.search = new URLSearchParams({ next: "/gex" }).toString();
    api.loginEmail.mockRejectedValue({
      response: { data: { detail: "Invalid credentials" } },
      message: "Invalid credentials",
    });

    const { container } = mountLogin();
    await flushAuth();

    const emailInput = container.querySelector("#login-email");
    typeInto(emailInput, "trader@example.com");
    typeInto(container.querySelector("#login-password"), "wrongpass");
    click(container.querySelector('[data-testid="login-submit"]'));
    await flushAuth();

    expect(container.querySelector('[data-testid="login-error"]').textContent).toContain(
      "Invalid credentials"
    );
    expect(container.querySelector("h1").textContent).toContain("Sign in to StrikeNova");
    expect(container.querySelector("#login-email").value).toBe("trader@example.com");
    expect(h.routerReplace).not.toHaveBeenCalled();
  });

  it("falls back to /dashboard when next is an external URL", async () => {
    h.search = new URLSearchParams({ next: "https://evil.example" }).toString();

    const { container } = mountLogin();
    await flushAuth();

    typeInto(container.querySelector("#login-email"), "trader@example.com");
    typeInto(container.querySelector("#login-password"), "secretpass123");
    click(container.querySelector('[data-testid="login-submit"]'));
    await flushAuth();

    expect(h.routerReplace).toHaveBeenCalledWith("/dashboard");
  });

  it("creates an account and signs the user in", async () => {
    h.search = new URLSearchParams({ next: "/paper-desk?tab=orders" }).toString();

    const { container } = mountLogin();
    await flushAuth();

    click(findButton(container, "Create Account"));
    await harness.flush();

    typeInto(container.querySelector("#login-display-name"), "New Trader");
    typeInto(container.querySelector("#login-email"), "new@example.com");
    typeInto(container.querySelector("#login-password"), "password123");
    click(container.querySelector('[data-testid="login-submit"]'));
    await flushAuth();

    expect(api.registerEmail).toHaveBeenCalledWith("new@example.com", "password123", "New Trader");
    expect(api.loginEmail).toHaveBeenCalledWith("new@example.com", "password123");
    expect(h.routerReplace).toHaveBeenCalledWith("/paper-desk?tab=orders");
  });

  it("shows a distinct session-check error with Retry while keeping the form available", async () => {
    api.getStatus.mockRejectedValueOnce(new Error("session endpoint down"));

    const { container } = mountLogin();
    await flushAuth();

    const notice = container.querySelector('[data-testid="login-session-error"]');
    expect(notice).not.toBeNull();
    expect(notice.textContent).toContain("Could not check your session");
    expect(notice.textContent).toContain("session endpoint down");
    expect(container.querySelector("#login-email")).not.toBeNull();
    expect(container.querySelector('[data-testid="login-error"]')).toBeNull();

    api.getStatus.mockResolvedValueOnce({ logged_in: false });
    click(findButton(notice, "Retry"));
    await flushAuth();

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(container.querySelector('[data-testid="login-session-error"]')).toBeNull();
    expect(container.querySelector("#login-email")).not.toBeNull();
  });
});
