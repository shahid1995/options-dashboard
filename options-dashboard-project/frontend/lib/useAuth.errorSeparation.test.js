// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, click } from "@/test/appTestUtils";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("./session", async () => (await import("@/test/authMocks")).cookieSessionMock());
vi.mock("./api", async () => (await import("@/test/authMocks")).authApiMock());

import { useAuth } from "./useAuth";
import * as session from "./session";
import * as api from "./api";

function Probe() {
  const auth = useAuth();
  return React.createElement(
    "div",
    null,
    React.createElement("span", { "data-auth-error": "true" }, auth.authError || ""),
    React.createElement("span", { "data-session-error": "true" }, auth.sessionError || ""),
    React.createElement("button", { type: "button", onClick: () => auth.login("bad@example.com", "badpass").catch(() => {}) }, "Login fail"),
    React.createElement("button", { type: "button", onClick: () => auth.register("bad@example.com", "badpass", "Bad").catch(() => {}) }, "Register fail"),
    React.createElement("button", { type: "button", onClick: () => auth.loginWithGoogle("bad-token").catch(() => {}) }, "Google fail"),
    React.createElement("button", { type: "button", onClick: () => auth.clearAuthError() }, "Clear auth error"),
    React.createElement("button", { type: "button", onClick: () => auth.refresh() }, "Refresh")
  );
}

let mounted = [];

beforeEach(() => {
  vi.resetAllMocks();
  mounted = [];
  session.getSessionId.mockReturnValue(null);
  api.getStatus.mockResolvedValue({ logged_in: false });
  api.getMe.mockResolvedValue(null);
});

afterEach(() => {
  mounted.forEach(({ unmountAll }) => unmountAll());
});

function mountProbe() {
  const harness = createMounter(Probe);
  mounted.push(harness);
  return harness;
}

describe("useAuth — error separation", () => {
  it("sets authError but not sessionError on failed login", async () => {
    api.loginEmail.mockRejectedValue({ response: { data: { detail: "Bad credentials" } }, message: "Bad credentials" });
    const harness = mountProbe();
    const { container } = harness.mount();
    await harness.flush();
    click(container.querySelectorAll("button")[0]);
    await harness.flush();
    const authErr = container.querySelector('[data-auth-error="true"]').textContent;
    const sessErr = container.querySelector('[data-session-error="true"]').textContent;
    expect(authErr).toBe("Bad credentials");
    expect(sessErr).toBe("");
  });

  it("clears authError via clearAuthError", async () => {
    api.loginEmail.mockRejectedValue({ response: { data: { detail: "Bad credentials" } }, message: "Bad credentials" });
    const harness = mountProbe();
    const { container } = harness.mount();
    await harness.flush();
    click(container.querySelectorAll("button")[0]);
    await harness.flush();
    click(container.querySelectorAll("button")[3]);
    await harness.flush();
    const authErr = container.querySelector('[data-auth-error="true"]').textContent;
    expect(authErr).toBe("");
  });

  it("sets authError but not sessionError on failed registration", async () => {
    api.registerEmail.mockRejectedValue({ response: { data: { detail: "Email taken" } }, message: "Email taken" });
    const harness = mountProbe();
    const { container } = harness.mount();
    await harness.flush();
    click(container.querySelectorAll("button")[1]);
    await harness.flush();
    const authErr = container.querySelector('[data-auth-error="true"]').textContent;
    const sessErr = container.querySelector('[data-session-error="true"]').textContent;
    expect(authErr).toBe("Email taken");
    expect(sessErr).toBe("");
  });

  it("sets authError but not sessionError on failed Google login", async () => {
    api.loginGoogle.mockRejectedValue({ response: { data: { detail: "Google failed" } }, message: "Google failed" });
    const harness = mountProbe();
    const { container } = harness.mount();
    await harness.flush();
    click(container.querySelectorAll("button")[2]);
    await harness.flush();
    const authErr = container.querySelector('[data-auth-error="true"]').textContent;
    const sessErr = container.querySelector('[data-session-error="true"]').textContent;
    expect(authErr).toBe("Google failed");
    expect(sessErr).toBe("");
  });

  it("sets sessionError but not authError on session check failure", async () => {
    api.getStatus.mockRejectedValue({ response: { status: 500, data: { detail: "Server down" } }, message: "Server down" });
    const harness = mountProbe();
    const { container } = harness.mount();
    await harness.flush();
    const authErr = container.querySelector('[data-auth-error="true"]').textContent;
    const sessErr = container.querySelector('[data-session-error="true"]').textContent;
    expect(authErr).toBe("");
    expect(sessErr).toBe("Server down");
  });
});
