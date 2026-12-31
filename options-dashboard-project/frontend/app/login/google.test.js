// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, stubMatchMedia, click } from "@/test/appTestUtils";

const SENDER = "https://options-dashboard-git-feat-authenticated-app-709c15-claude-109a.vercel.app";

const h = vi.hoisted(() => {
  process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID = "test-client-id";
  process.env.NEXT_PUBLIC_PUBLIC_APP_URL =
    "https://options-dashboard-git-feat-authenticated-app-709c15-claude-109a.vercel.app";
});

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(""),
  usePathname: () => "/login",
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(),
  getMe: vi.fn(),
  logoutUser: vi.fn(),
  loginEmail: vi.fn(),
  registerEmail: vi.fn(),
  loginGoogle: vi.fn(),
  loginUrl: () => "http://localhost:8000/auth/login",
  getGoogleState: vi.fn(),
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

let harness = null;

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia(false);
  api.getStatus.mockResolvedValue({ logged_in: false });
  api.getMe.mockResolvedValue({ user_id: "user-1", display_name: "Trader" });
});

afterEach(() => {
  harness?.unmountAll();
  harness = null;
  document.body.innerHTML = "";
});

async function flushAuth(target = harness) {
  for (let i = 0; i < 10; i += 1) await target.flush();
}

function mountLogin() {
  harness = createMounter(LoginPage);
  return harness.mount();
}

describe("Dedicated /login Google login", () => {
  it("uses the configured sender as redirect_uri", async () => {
    api.getGoogleState.mockResolvedValue({ state: "signed.state", nonce: "nonce-1" });
    const originalLocation = window.location;
    const locationMock = { href: "" };
    Object.defineProperty(window, "location", { value: locationMock, writable: true });

    const { container } = mountLogin();
    await flushAuth();

    const btn = container.querySelector('[data-testid="login-google-btn"]');
    click(btn);
    await flushAuth();

    expect(api.getGoogleState).toHaveBeenCalledTimes(1);
    expect(locationMock.href).toContain("redirect_uri=" + encodeURIComponent(SENDER));

    Object.defineProperty(window, "location", { value: originalLocation, writable: true });
  });

  it("prevents duplicate getGoogleState requests on rapid clicks", async () => {
    let resolveState;
    api.getGoogleState.mockImplementation(
      () => new Promise((resolve) => { resolveState = resolve; })
    );

    const { container } = mountLogin();
    await flushAuth();

    const btn = container.querySelector('[data-testid="login-google-btn"]');
    click(btn);
    click(btn);
    click(btn);

    expect(api.getGoogleState).toHaveBeenCalledTimes(1);

    resolveState({ state: "s", nonce: "n" });
    await flushAuth();
  });

  it("releases the lock and allows retry after failure", async () => {
    api.getGoogleState.mockRejectedValueOnce(new Error("boom"));

    const { container } = mountLogin();
    await flushAuth();

    const btn = container.querySelector('[data-testid="login-google-btn"]');
    click(btn);
    await flushAuth();

    expect(api.getGoogleState).toHaveBeenCalledTimes(1);

    api.getGoogleState.mockResolvedValueOnce({ state: "s2", nonce: "n2" });
    const originalLocation = window.location;
    const locationMock = { href: "" };
    Object.defineProperty(window, "location", { value: locationMock, writable: true });

    click(btn);
    await flushAuth();

    expect(api.getGoogleState).toHaveBeenCalledTimes(2);

    Object.defineProperty(window, "location", { value: originalLocation, writable: true });
  });

  it("shows an error when sender configuration is missing", async () => {
    const prev = process.env.NEXT_PUBLIC_PUBLIC_APP_URL;
    delete process.env.NEXT_PUBLIC_PUBLIC_APP_URL;

    api.getGoogleState.mockResolvedValue({ state: "s", nonce: "n" });

    const { container } = mountLogin();
    await flushAuth();

    const btn = container.querySelector('[data-testid="login-google-btn"]');
    click(btn);
    await flushAuth();

    const err = container.querySelector('[data-testid="login-google-error"]');
    expect(err).not.toBeNull();
    expect(err.textContent).toContain("not configured");

    process.env.NEXT_PUBLIC_PUBLIC_APP_URL = prev;
  });
});
