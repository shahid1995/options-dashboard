// @vitest-environment jsdom
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter } from "@/test/appTestUtils";

vi.mock("@/lib/useAuth", () => ({ useAuth: vi.fn() }));
vi.mock("@/lib/api", () => ({
  loginUrl: () => "http://localhost:8000/auth/login",
  connectBroker: vi.fn(),
  connectAnalyticsToken: vi.fn(),
  getAnalyticsTokenStatus: vi.fn(),
  removeAnalyticsToken: vi.fn(),
}));

import { AnalyticsTokenSection } from "./page";
import { getAnalyticsTokenStatus, connectAnalyticsToken, removeAnalyticsToken } from "@/lib/api";

describe("AnalyticsTokenSection — empty status responses", () => {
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

  it("shows an unavailable status when the initial status request returns null", async () => {
    getAnalyticsTokenStatus.mockResolvedValueOnce(null);
    const { container } = harness.mount();
    await harness.flush();

    expect(container.textContent).toContain("STATUS UNAVAILABLE");
    expect(container.textContent).toContain("Analytics Token status could not be verified");
    expect(container.textContent).not.toContain("Replace Analytics Token");
  });

  it("shows an unavailable status when the initial status request returns undefined", async () => {
    getAnalyticsTokenStatus.mockResolvedValueOnce(undefined);
    const { container } = harness.mount();
    await harness.flush();

    expect(container.textContent).toContain("STATUS UNAVAILABLE");
    expect(container.textContent).toContain("Analytics Token status could not be verified");
  });

  it("retains a previously confirmed connected status when a refresh returns null", async () => {
    const { click } = await import("@/test/appTestUtils");
    getAnalyticsTokenStatus
      .mockResolvedValueOnce({ has_analytics_token: true, valid: true, status: "connected" })
      .mockResolvedValueOnce(null);
    removeAnalyticsToken.mockRejectedValue({ response: { data: { detail: "remove failed" } }, message: "remove failed" });
    const { container } = harness.mount();
    await harness.flush();
    expect(container.textContent).toContain("CONNECTED");

    const removeBtn = [...container.querySelectorAll("button")].find((b) =>
      b.textContent.trim().includes("Remove Analytics Token")
    );
    click(removeBtn);
    await harness.flush();

    expect(container.textContent).toContain("CONNECTED");
    expect(container.textContent).toContain("Analytics Token status could not be verified");
    // The user is not prompted to re-enter a token solely because status is empty.
    expect(container.textContent).not.toContain("Replace Analytics Token");
  });
});
