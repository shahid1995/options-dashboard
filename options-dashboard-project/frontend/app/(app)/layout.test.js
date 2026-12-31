// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React, { useEffect } from "react";
import { createMounter, stubMatchMedia, click } from "@/test/appTestUtils";

const h = vi.hoisted(() => ({
  pathname: "/dashboard",
  search: "",
  routerReplace: vi.fn(),
  childEffect: vi.fn(),
}));

vi.mock("next/navigation", () => ({
  usePathname: () => h.pathname,
  useSearchParams: () => new URLSearchParams(h.search),
  useRouter: () => ({ replace: h.routerReplace, push: vi.fn() }),
}));

vi.mock("@/components/Shell", async () => {
  const React = await import("react");
  return {
    default: function MockShell({ children }) {
      return React.createElement(
        "div",
        { "data-testid": "app-shell" },
        React.createElement("header", null, "StrikeNova shell"),
        children
      );
    },
  };
});

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(),
  getMe: vi.fn(),
  getMarketStatus: vi.fn(),
  logoutUser: vi.fn(),
  loginEmail: vi.fn(),
  registerEmail: vi.fn(),
  loginGoogle: vi.fn(),
  getPaperCapital: vi.fn(),
}));

vi.mock("@/lib/session", () => ({
  getSessionId: vi.fn(() => null),
  setSessionId: vi.fn(),
  clearSessionId: vi.fn(),
  captureSessionFromUrl: vi.fn(),
  captureGoogleIdTokenFromUrl: vi.fn(() => null),
}));

import AppLayout from "./layout";
import { useAuth } from "@/lib/useAuth";
import { buildLoginPath } from "@/lib/redirect";
import * as api from "@/lib/api";
import * as session from "@/lib/session";

function ProtectedChild() {
  useEffect(() => {
    h.childEffect();
  }, []);
  return React.createElement("div", { "data-testid": "protected-child" }, "Protected content");
}

function LogoutProbe() {
  const { logout } = useAuth();
  return React.createElement(
    "button",
    { type: "button", "data-testid": "logout-probe", onClick: logout },
    "Sign out"
  );
}

function makeHarness(children) {
  const content = children || React.createElement(ProtectedChild);
  function Wrapper() {
    return React.createElement(AppLayout, null, content);
  }
  return createMounter(Wrapper);
}

async function flushAuth(harness) {
  for (let i = 0; i < 10; i += 1) await harness.flush();
}

function retryButton(container) {
  return [...container.querySelectorAll("button")].find((b) => b.textContent.trim() === "Retry");
}

let harness = null;

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia(false);
  h.pathname = "/dashboard";
  h.search = "";
  h.routerReplace = vi.fn();
  h.childEffect = vi.fn();
  api.getStatus.mockResolvedValue({ logged_in: false });
  api.getMe.mockResolvedValue({ user_id: "user-1", display_name: "Trader" });
  api.logoutUser.mockResolvedValue({ ok: true });
  api.getMarketStatus.mockResolvedValue({ status: "closed", open: false });
  session.getSessionId.mockReturnValue(null);
  session.captureGoogleIdTokenFromUrl.mockReturnValue(null);
});

afterEach(() => {
  harness?.unmountAll();
  harness = null;
  document.body.innerHTML = "";
});

describe("Protected route layout guard — all six routes", () => {
  it.each([
    ["/dashboard", "", "/dashboard"],
    ["/market", "tab=chain&symbol=NIFTY", "/market?tab=chain&symbol=NIFTY"],
    ["/paper", "", "/paper"],
    ["/paper-desk", "tab=orders", "/paper-desk?tab=orders"],
    ["/gex", "", "/gex"],
    ["/settings", "section=broker", "/settings?section=broker"],
  ])(
    "redirects signed-out visitor on %s to /login and renders no shell or protected content",
    async (pathname, search, expectedNext) => {
      h.pathname = pathname;
      h.search = search;
      api.getStatus.mockResolvedValue({ logged_in: false });

      harness = makeHarness();
      const { container } = harness.mount();
      await flushAuth(harness);

      expect(container.querySelector('[data-testid="app-shell"]')).toBeNull();
      expect(container.querySelector("header")).toBeNull();
      expect(container.querySelector('[data-testid="protected-child"]')).toBeNull();
      expect(h.childEffect).not.toHaveBeenCalled();
      expect(api.getMe).not.toHaveBeenCalled();
      expect(h.routerReplace).toHaveBeenCalledTimes(1);
      expect(h.routerReplace).toHaveBeenCalledWith(buildLoginPath(expectedNext));
    }
  );
});

describe("Protected route layout guard — auth states", () => {
  it("shows a neutral full-page loading state without shell or protected content", async () => {
    api.getStatus.mockReturnValue(new Promise(() => {}));
    harness = makeHarness();
    const { container } = harness.mount();
    await harness.flush();

    expect(container.querySelector('[role="status"]')).not.toBeNull();
    expect(container.textContent).toContain("Checking your session");
    expect(container.querySelector('[data-testid="app-shell"]')).toBeNull();
    expect(container.querySelector('[data-testid="protected-child"]')).toBeNull();
    expect(h.routerReplace).not.toHaveBeenCalled();
  });

  it("shows a retryable session-verification error instead of reporting signed out", async () => {
    api.getStatus.mockRejectedValueOnce(new Error("network down"));
    harness = makeHarness();
    const { container } = harness.mount();
    await flushAuth(harness);

    expect(container.querySelector('[data-testid="app-shell"]')).toBeNull();
    expect(container.querySelector('[data-testid="protected-child"]')).toBeNull();
    expect(container.textContent).toContain("Could not check your session");
    expect(container.textContent).toContain("network down");
    expect(container.textContent).not.toContain("Signed out");
    expect(h.routerReplace).not.toHaveBeenCalled();
    expect(session.clearSessionId).not.toHaveBeenCalled();

    api.getStatus.mockResolvedValueOnce({ logged_in: true });
    api.getMe.mockResolvedValueOnce({ user_id: "user-1", display_name: "Trader" });
    click(retryButton(container));
    await flushAuth(harness);

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(container.querySelector('[data-testid="app-shell"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="protected-child"]')).not.toBeNull();
    expect(h.childEffect).toHaveBeenCalledTimes(1);
  });

  it("shows a full-page inactive-account state without shell or redirect", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockRejectedValue({
      response: { status: 403 },
      message: "StrikeNova account is not active",
    });

    harness = makeHarness();
    const { container } = harness.mount();
    await flushAuth(harness);

    expect(container.querySelector('[data-testid="app-shell"]')).toBeNull();
    expect(container.querySelector('[data-testid="protected-child"]')).toBeNull();
    expect(container.textContent).toContain("Your account is not active");
    expect(container.textContent).toContain("StrikeNova account is not active");
    expect(retryButton(container)).toBeTruthy();
    expect(h.routerReplace).not.toHaveBeenCalled();
    expect(session.clearSessionId).not.toHaveBeenCalled();
  });

  it("redirects an expired 401 session to /login with reason=expired and the destination preserved", async () => {
    h.pathname = "/market";
    h.search = "tab=chain&symbol=NIFTY";
    api.getStatus.mockRejectedValue({
      response: { status: 401 },
      message: "Not authenticated",
    });

    harness = makeHarness();
    const { container } = harness.mount();
    await flushAuth(harness);

    expect(container.querySelector('[data-testid="app-shell"]')).toBeNull();
    expect(container.querySelector('[data-testid="protected-child"]')).toBeNull();
    expect(session.clearSessionId).toHaveBeenCalled();
    expect(h.routerReplace).toHaveBeenCalledTimes(1);
    expect(h.routerReplace).toHaveBeenCalledWith(
      buildLoginPath("/market?tab=chain&symbol=NIFTY", "expired")
    );
  });

  it("renders the shell and protected content only after authentication is confirmed", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue({ user_id: "user-1", display_name: "Trader" });

    harness = makeHarness();
    const { container } = harness.mount();
    await flushAuth(harness);

    expect(container.querySelector('[data-testid="app-shell"]')).not.toBeNull();
    expect(container.querySelector("header").textContent).toContain("StrikeNova shell");
    expect(container.querySelector('[data-testid="protected-child"]')).not.toBeNull();
    expect(h.childEffect).toHaveBeenCalledTimes(1);
    expect(h.routerReplace).not.toHaveBeenCalled();
  });

  it("removes protected content and redirects to /login after logout", async () => {
    h.pathname = "/paper-desk";
    h.search = "tab=orders";
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue({ user_id: "user-1", display_name: "Trader" });

    const children = React.createElement(
      React.Fragment,
      null,
      React.createElement(LogoutProbe),
      React.createElement(ProtectedChild)
    );
    harness = makeHarness(children);
    const { container } = harness.mount();
    await flushAuth(harness);
    expect(container.querySelector('[data-testid="app-shell"]')).not.toBeNull();

    click(container.querySelector('[data-testid="logout-probe"]'));
    await flushAuth(harness);

    expect(api.logoutUser).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[data-testid="app-shell"]')).toBeNull();
    expect(container.querySelector('[data-testid="protected-child"]')).toBeNull();
    expect(h.routerReplace).toHaveBeenCalledTimes(1);
    expect(h.routerReplace).toHaveBeenCalledWith(buildLoginPath("/paper-desk?tab=orders"));
  });
});
