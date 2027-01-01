// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, stubMatchMedia, click } from "@/test/appTestUtils";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/lib/useAuth", () => ({
  useAuth: vi.fn(),
}));

vi.mock("@/lib/session", async () => (await import("@/test/authMocks")).cookieSessionMock());
vi.mock("@/lib/api", async () => (await import("./brokersTestMocks")).brokersApiMock());
vi.mock("../paper/BrokerConnectionPanel", async () =>
  (await import("./brokersTestMocks")).brokerConnectionPanelMock()
);
vi.mock("../settings/page", async () =>
  (await import("./brokersTestMocks")).settingsSectionsMock()
);

import ConnectionsPage from "./page";
import { useAuth } from "@/lib/useAuth";
import * as api from "@/lib/api";

let harness = null;

beforeEach(() => {
  vi.clearAllMocks();
  stubMatchMedia(false);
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

describe("ConnectionsPage — signed-in transient auth failure", () => {
  it("shows a visible retry warning while keeping the Connections content", async () => {
    const refresh = vi.fn();
    useAuth.mockReturnValue({
      user: { user_id: "user-1", email: "cookie@test.com" },
      isLoggedIn: true,
      loading: false,
      error: "Could not reach the server. Check your connection and try again.",
      accountInactive: false,
      refresh,
    });
    harness = createMounter(ConnectionsPage);

    const { container } = harness.mount();
    await harness.flush();

    expect(container.textContent).toContain("Could not reach the server");
    expect(container.textContent).toContain("Retry");
    expect(container.textContent).toContain("Connections");
    expect(container.textContent).toContain("StrikeNova Identity");
    expect(container.textContent).not.toContain("You are not signed in");
    expect(container.textContent).not.toContain("Could not check your session");

    const retry = [...container.querySelectorAll("button")].find(
      (button) => button.textContent === "Retry"
    );
    click(retry);

    expect(refresh).toHaveBeenCalledTimes(1);
  });
});
