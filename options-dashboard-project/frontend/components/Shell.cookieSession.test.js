// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, stubMatchMedia, click } from "@/test/appTestUtils";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("next/navigation", () => ({
  usePathname: () => "/brokers",
  useRouter: () => ({ replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock("@/lib/session", () => ({
  getSessionId: vi.fn(() => null),
  setSessionId: vi.fn(),
  clearSessionId: vi.fn(),
  captureSessionFromUrl: vi.fn(),
  captureGoogleIdTokenFromUrl: vi.fn(() => null),
}));

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(),
  getMe: vi.fn(),
  getMarketStatus: vi.fn(),
  logoutUser: vi.fn(),
  loginEmail: vi.fn(),
  registerEmail: vi.fn(),
  loginGoogle: vi.fn(),
}));

import Shell from "./Shell";
import { AuthProvider, useAuth } from "@/lib/useAuth";
import * as api from "@/lib/api";
import * as session from "@/lib/session";

let harness = null;

function AuthProbe() {
  const auth = useAuth();
  const state = auth.loading
    ? "loading"
    : auth.accountInactive
      ? "inactive"
      : auth.error
        ? `error:${auth.error}`
        : auth.isLoggedIn
          ? `user:${auth.user?.user_id}`
          : "signed-out";
  return (
    <div>
      <span
        data-testid="auth-probe"
        data-signed-in={String(auth.isLoggedIn)}
        data-inactive={String(auth.accountInactive)}
        data-error={auth.error || ""}
      >
        {state}
      </span>
      <button type="button" onClick={auth.refresh}>
        Refresh
      </button>
    </div>
  );
}

function TestApp() {
  return (
    <AuthProvider>
      <Shell>
        <AuthProbe />
      </Shell>
    </AuthProvider>
  );
}

function probe(container) {
  return container.querySelector('[data-testid="auth-probe"]');
}

beforeEach(() => {
  vi.clearAllMocks();
  stubMatchMedia(false);
  window.localStorage.clear();
  window.sessionStorage.clear();
  session.getSessionId.mockReturnValue(null);
  session.captureGoogleIdTokenFromUrl.mockReturnValue(null);
  api.getStatus.mockResolvedValue({ logged_in: true });
  api.getMe.mockResolvedValue({ user_id: "user-1", display_name: "Cookie User" });
  api.getMarketStatus.mockResolvedValue({ status: "closed", open: false });
  api.logoutUser.mockResolvedValue({ ok: true });
});

afterEach(() => {
  harness?.unmountAll();
  harness = null;
  document.body.innerHTML = "";
  window.localStorage.clear();
  window.sessionStorage.clear();
});

async function flushAuth() {
  for (let i = 0; i < 8; i += 1) await harness.flush();
}

describe("Shell top bar — shared backend auth state", () => {
  it("shows the cookie-only user in the shell and page with one backend auth check", async () => {
    harness = createMounter(TestApp);
    const { container } = harness.mount();

    await flushAuth();

    const header = container.querySelector("header");
    expect(session.getSessionId).not.toHaveBeenCalled();
    expect(window.localStorage.length).toBe(0);
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
    expect(header.textContent).toContain("Cookie User");
    expect(header.textContent).not.toContain("Sign In");
    expect(header.querySelector('button[aria-label="Sign out"]')).not.toBeNull();
    expect(probe(container).textContent).toBe("user:user-1");
  });

  it("still works with a stored session ID", async () => {
    window.localStorage.setItem("options_dashboard_session_id", "stored-session-id");
    session.getSessionId.mockReturnValue("stored-session-id");
    harness = createMounter(TestApp);
    const { container } = harness.mount();

    await flushAuth();

    const header = container.querySelector("header");
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
    expect(header.textContent).toContain("Cookie User");
    expect(header.textContent).not.toContain("Sign In");
    expect(probe(container).getAttribute("data-signed-in")).toBe("true");
  });

  it("shows Sign In when the backend reports logged_in false", async () => {
    api.getStatus.mockResolvedValue({ logged_in: false });
    harness = createMounter(TestApp);
    const { container } = harness.mount();

    await flushAuth();

    const header = container.querySelector("header");
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).not.toHaveBeenCalled();
    expect(session.clearSessionId).toHaveBeenCalled();
    expect(header.textContent).toContain("Sign In");
    expect(header.textContent).not.toContain("Cookie User");
    expect(probe(container).textContent).toBe("signed-out");
  });

  it("shows Sign In when the backend returns 401", async () => {
    api.getStatus.mockRejectedValue({ response: { status: 401 }, message: "Not authenticated" });
    harness = createMounter(TestApp);
    const { container } = harness.mount();

    await flushAuth();

    const header = container.querySelector("header");
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).not.toHaveBeenCalled();
    expect(session.clearSessionId).toHaveBeenCalled();
    expect(header.textContent).toContain("Sign In");
    expect(header.textContent).not.toContain("Cookie User");
    expect(probe(container).textContent).toBe("signed-out");
  });

  it("shows Sign In and the inactive state for 403, not a normally authenticated user", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockRejectedValue({
      response: { status: 403 },
      message: "StrikeNova account is not active",
    });
    harness = createMounter(TestApp);
    const { container } = harness.mount();

    await flushAuth();

    const header = container.querySelector("header");
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(header.textContent).toContain("Sign In");
    expect(header.textContent).not.toContain("Cookie User");
    expect(header.querySelector('button[aria-label="Sign out"]')).toBeNull();
    expect(probe(container).textContent).toBe("inactive");
    expect(probe(container).getAttribute("data-signed-in")).toBe("false");
    expect(probe(container).getAttribute("data-inactive")).toBe("true");
  });

  it("keeps an already signed-in user visible when a network check fails", async () => {
    harness = createMounter(TestApp);
    const { container } = harness.mount();
    await flushAuth();
    expect(probe(container).getAttribute("data-signed-in")).toBe("true");

    api.getStatus.mockRejectedValueOnce({
      message: "Could not reach the server. Check your connection and try again.",
    });
    click([...container.querySelectorAll("button")].find((b) => b.textContent === "Refresh"));
    await flushAuth();

    const header = container.querySelector("header");
    expect(header.textContent).toContain("Cookie User");
    expect(header.textContent).not.toContain("Sign In");
    expect(header.querySelector('button[aria-label="Sign out"]')).not.toBeNull();
    expect(probe(container).getAttribute("data-signed-in")).toBe("true");
    expect(probe(container).getAttribute("data-inactive")).toBe("false");
    expect(probe(container).getAttribute("data-error")).toContain("Could not reach the server");
    expect(session.clearSessionId).not.toHaveBeenCalled();
  });

  it("keeps an already signed-in user visible when a check returns HTTP 5xx", async () => {
    harness = createMounter(TestApp);
    const { container } = harness.mount();
    await flushAuth();

    api.getStatus.mockRejectedValueOnce({
      response: { status: 503 },
      message: "Service unavailable",
    });
    click([...container.querySelectorAll("button")].find((b) => b.textContent === "Refresh"));
    await flushAuth();

    const header = container.querySelector("header");
    expect(header.textContent).toContain("Cookie User");
    expect(header.textContent).not.toContain("Sign In");
    expect(probe(container).getAttribute("data-signed-in")).toBe("true");
    expect(probe(container).getAttribute("data-inactive")).toBe("false");
    expect(probe(container).getAttribute("data-error")).toBe("Service unavailable");
    expect(session.clearSessionId).not.toHaveBeenCalled();
  });

  it("moves the shell and page to inactive together when a refresh gets 403", async () => {
    harness = createMounter(TestApp);
    const { container } = harness.mount();
    await flushAuth();
    expect(probe(container).getAttribute("data-signed-in")).toBe("true");

    api.getStatus.mockResolvedValueOnce({ logged_in: true });
    api.getMe.mockRejectedValueOnce({
      response: { status: 403 },
      message: "StrikeNova account is not active",
    });
    click([...container.querySelectorAll("button")].find((b) => b.textContent === "Refresh"));
    await flushAuth();

    const header = container.querySelector("header");
    expect(header.textContent).toContain("Sign In");
    expect(header.textContent).not.toContain("Cookie User");
    expect(probe(container).textContent).toBe("inactive");
    expect(probe(container).getAttribute("data-signed-in")).toBe("false");
  });
});
