// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, stubMatchMedia, click } from "@/test/appTestUtils";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

// Cookie-only session: no session ID in browser storage.
vi.mock("@/lib/session", async () => (await import("@/test/authMocks")).cookieSessionMock());
vi.mock("@/lib/api", async () => (await import("./brokersTestMocks")).brokersApiMock());
vi.mock("../paper/BrokerConnectionPanel", async () =>
  (await import("./brokersTestMocks")).brokerConnectionPanelMock()
);
vi.mock("../settings/page", async () =>
  (await import("./brokersTestMocks")).settingsSectionsMock()
);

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

  it("shows a generic forbidden error without claiming a plan restriction", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue({ user_id: "user-1", email: "cookie@test.com" });
    api.getAnalyticsTokenStatus.mockResolvedValue({
      has_analytics_token: true,
      valid: false,
      status: "forbidden",
      message: "Upstox refused market-data access for this token (HTTP 403 forbidden). Check the token and app permissions.",
    });
    harness = createMounter(ConnectionsPage);

    const { container } = harness.mount();
    await harness.flush();

    expect(container.textContent).toContain("Market Data Access");
    expect(container.textContent).toContain("Access denied");
    expect(container.textContent).toContain("HTTP 403 forbidden");
    expect(container.textContent).not.toContain("Upstox Plus");
  });

  it("shows an invalid market-data token instead of a connected state", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue({ user_id: "user-1", email: "cookie@test.com" });
    api.getAnalyticsTokenStatus.mockResolvedValue({
      has_analytics_token: true,
      valid: false,
      status: "invalid",
      message: "Upstox rejected this Analytics Token as invalid or expired.",
    });
    harness = createMounter(ConnectionsPage);

    const { container } = harness.mount();
    await harness.flush();

    expect(container.textContent).toContain("Market Data Access");
    expect(container.textContent).toContain("Invalid token");
    expect(container.textContent).toContain("Upstox rejected this Analytics Token as invalid or expired.");
    expect(container.textContent).not.toContain("Market Data AccessConnected");
  });
});
