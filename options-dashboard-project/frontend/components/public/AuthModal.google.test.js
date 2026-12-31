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
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

vi.mock("@/lib/api", () => ({
  loginUrl: () => "http://localhost:8000/auth/login",
  registerEmail: vi.fn(),
  loginEmail: vi.fn(),
  loginGoogle: vi.fn(),
  getGoogleState: vi.fn(),
}));

vi.mock("@/lib/session", () => ({
  getSessionId: vi.fn(() => null),
  setSessionId: vi.fn(),
  clearSessionId: vi.fn(),
}));

import AuthModal from "./AuthModal";
import * as api from "@/lib/api";

let harness = null;

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia(false);
});

afterEach(() => {
  harness?.unmountAll();
  harness = null;
  document.body.innerHTML = "";
});

function Wrapper() {
  return React.createElement(AuthModal, { open: true, onClose: vi.fn(), onAuth: vi.fn() });
}

function mountModal() {
  harness = createMounter(Wrapper);
  return harness.mount();
}

describe("AuthModal Google login", () => {
  it("uses the configured sender as redirect_uri", async () => {
    api.getGoogleState.mockResolvedValue({ state: "signed.state", nonce: "nonce-1" });
    // capture window.location assignment
    const originalLocation = window.location;
    const locationMock = { href: "" };
    Object.defineProperty(window, "location", { value: locationMock, writable: true });

    const { container } = mountModal();
    await harness.flush();

    const btn = container.querySelector('[data-testid="auth-google-btn"] button');
    click(btn);
    await harness.flush();

    expect(api.getGoogleState).toHaveBeenCalledTimes(1);
    expect(locationMock.href).toContain("redirect_uri=" + encodeURIComponent(SENDER));

    Object.defineProperty(window, "location", { value: originalLocation, writable: true });
  });

  it("prevents duplicate getGoogleState requests on rapid clicks", async () => {
    let resolveState;
    api.getGoogleState.mockImplementation(
      () => new Promise((resolve) => { resolveState = resolve; })
    );

    const { container } = mountModal();
    await harness.flush();

    const btn = container.querySelector('[data-testid="auth-google-btn"] button');
    click(btn);
    click(btn);
    click(btn);

    expect(api.getGoogleState).toHaveBeenCalledTimes(1);

    // cleanup
    resolveState({ state: "s", nonce: "n" });
    await harness.flush();
  });

  it("releases the lock and allows retry after failure", async () => {
    api.getGoogleState.mockRejectedValueOnce(new Error("boom"));
    const { container } = mountModal();
    await harness.flush();

    const btn = container.querySelector('[data-testid="auth-google-btn"] button');
    click(btn);
    await harness.flush();

    expect(api.getGoogleState).toHaveBeenCalledTimes(1);

    api.getGoogleState.mockResolvedValueOnce({ state: "s2", nonce: "n2" });
    const originalLocation = window.location;
    const locationMock = { href: "" };
    Object.defineProperty(window, "location", { value: locationMock, writable: true });

    click(btn);
    await harness.flush();

    expect(api.getGoogleState).toHaveBeenCalledTimes(2);

    Object.defineProperty(window, "location", { value: originalLocation, writable: true });
  });

  it("shows an error when configuration is missing", async () => {
    // Temporarily remove env
    const prev = process.env.NEXT_PUBLIC_PUBLIC_APP_URL;
    delete process.env.NEXT_PUBLIC_PUBLIC_APP_URL;
    // Re-import not possible; component reads at runtime via resolver, which reads process.env at call time, so okay.
    api.getGoogleState.mockResolvedValue({ state: "s", nonce: "n" });

    const { container } = mountModal();
    await harness.flush();

    const btn = container.querySelector('[data-testid="auth-google-btn"] button');
    click(btn);
    await harness.flush();

    // error should be shown in auth-error
    const err = container.querySelector('[data-testid="auth-error"]');
    expect(err).not.toBeNull();
    expect(err.textContent).toContain("not configured");

    process.env.NEXT_PUBLIC_PUBLIC_APP_URL = prev;
  });
});
