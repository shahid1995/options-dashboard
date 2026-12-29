// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, stubMatchMedia, click } from "@/test/appTestUtils";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

// Cookie-only session: no session ID in browser storage.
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
  logoutUser: vi.fn(),
  loginEmail: vi.fn(),
  registerEmail: vi.fn(),
  loginGoogle: vi.fn(),
  getAnalyticsTokenStatus: vi.fn(),
  getBrokerProfile: vi.fn(),
  getPaperCapital: vi.fn(),
  getMarketStatus: vi.fn(),
  isAuthError: vi.fn((e) => e?.response?.status === 401),
}));

vi.mock("../paper/BrokerConnectionPanel", () => ({ default: () => null }));
vi.mock("../settings/page", () => ({
  BrokerSection: () => null,
  AnalyticsTokenSection: () => null,
}));

import ConnectionsPage from "./page";
import * as session from "@/lib/session";
import * as api from "@/lib/api";

let harness = null;

beforeEach(() => {
  vi.clearAllMocks();
  stubMatchMedia(false);
  session.getSessionId.mockReturnValue(null);
  api.getAnalyticsTokenStatus.mockResolvedValue({ has_analytics_token: false });
  api.getBrokerProfile.mockResolvedValue({ status: "ok", profile: null });
  api.getPaperCapital.mockResolvedValue({});
  api.getMarketStatus.mockResolvedValue({});
});

afterEach(() => {
  harness?.unmountAll();
  harness = null;
  document.body.innerHTML = "";
});

describe("ConnectionsPage — cookie-only session", () => {
  it("renders the authenticated Connections view when a valid cookie session exists without local storage", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue({ user_id: "user-1", email: "cookie@test.com" });
    harness = createMounter(ConnectionsPage);

    const { container } = harness.mount();
    await harness.flush();

    expect(session.getSessionId).not.toHaveBeenCalled();
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain("Connections");
    expect(container.textContent).toContain("StrikeNova Identity");
    expect(container.textContent).not.toContain("You are not signed in");
  });

  it("shows the signed-out state when the backend reports no session", async () => {
    api.getStatus.mockResolvedValue({ logged_in: false });
    harness = createMounter(ConnectionsPage);

    const { container } = harness.mount();
    await harness.flush();

    expect(container.textContent).toContain("You are not signed in");
    expect(container.textContent).not.toContain("StrikeNova Identity");
  });

  it("shows a retry state instead of signed out when the auth check fails with a network error", async () => {
    api.getStatus.mockRejectedValueOnce({
      message: "Could not reach the server. Check your connection and try again.",
    });
    api.getStatus.mockResolvedValueOnce({ logged_in: true });
    api.getMe.mockResolvedValue({ user_id: "user-1", email: "cookie@test.com" });
    harness = createMounter(ConnectionsPage);

    const { container } = harness.mount();
    await harness.flush();

    expect(container.textContent).toContain("Could not check your session");
    expect(container.textContent).toContain("Retry");
    expect(container.textContent).not.toContain("You are not signed in");
    expect(session.clearSessionId).not.toHaveBeenCalled();

    const retry = [...container.querySelectorAll("button")].find((b) => b.textContent.includes("Retry"));
    click(retry);
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("Connections");
    expect(container.textContent).toContain("StrikeNova Identity");
  });

  it("keeps the retry state and stored session when a retry fails", async () => {
    api.getStatus.mockRejectedValue({
      message: "Could not reach the server. Check your connection and try again.",
    });
    harness = createMounter(ConnectionsPage);

    const { container } = harness.mount();
    await harness.flush();

    const retry = [...container.querySelectorAll("button")].find((b) => b.textContent.includes("Retry"));
    click(retry);
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(container.textContent).toContain("Could not check your session");
    expect(container.textContent).toContain("Retry");
    expect(container.textContent).not.toContain("You are not signed in");
  });

  it("shows the inactive-account state instead of protected content when /auth/me returns 403", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockRejectedValue({
      response: { status: 403 },
      message: "StrikeNova account is not active",
    });
    harness = createMounter(ConnectionsPage);

    const { container } = harness.mount();
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(container.textContent).toContain("Your account is not active");
    expect(container.textContent).toContain("Protected pages are unavailable");
    expect(container.textContent).toContain("Retry");
    expect(container.textContent).not.toContain("StrikeNova Identity");
    expect(container.textContent).not.toContain("Connections");
    expect(container.textContent).not.toContain("You are not signed in");
    expect(container.textContent).not.toContain("Could not check your session");
  });

  it("keeps the inactive state on a failed 403 retry and restores access after reactivation", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe
      .mockRejectedValueOnce({
        response: { status: 403 },
        message: "StrikeNova account is not active",
      })
      .mockRejectedValueOnce({
        response: { status: 403 },
        message: "StrikeNova account is not active",
      })
      .mockResolvedValueOnce({ user_id: "user-1", email: "cookie@test.com" });
    harness = createMounter(ConnectionsPage);

    const { container } = harness.mount();
    await harness.flush();

    let retry = [...container.querySelectorAll("button")].find((b) => b.textContent.includes("Retry"));
    click(retry);
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(api.getMe).toHaveBeenCalledTimes(2);
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(container.textContent).toContain("Your account is not active");
    expect(container.textContent).not.toContain("StrikeNova Identity");

    retry = [...container.querySelectorAll("button")].find((b) => b.textContent.includes("Retry"));
    click(retry);
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(3);
    expect(api.getMe).toHaveBeenCalledTimes(3);
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(container.textContent).toContain("Connections");
    expect(container.textContent).toContain("StrikeNova Identity");
    expect(container.textContent).not.toContain("Your account is not active");
  });
});
