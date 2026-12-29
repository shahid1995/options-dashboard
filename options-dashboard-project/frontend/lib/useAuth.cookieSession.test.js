// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, click } from "@/test/appTestUtils";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

// A valid session cookie may exist while browser storage has no session ID.
// getSessionId always returns null here to model that cookie-only session.
vi.mock("./session", () => ({
  getSessionId: vi.fn(() => null),
  setSessionId: vi.fn(),
  clearSessionId: vi.fn(),
  captureSessionFromUrl: vi.fn(),
  captureGoogleIdTokenFromUrl: vi.fn(() => null),
}));

vi.mock("./api", () => ({
  getStatus: vi.fn(),
  getMe: vi.fn(),
  logoutUser: vi.fn(),
  loginEmail: vi.fn(),
  registerEmail: vi.fn(),
  loginGoogle: vi.fn(),
}));

import { useAuth } from "./useAuth";
import * as session from "./session";
import * as api from "./api";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function stateText(auth) {
  if (auth.loading) return "loading";
  if (auth.accountInactive) {
    return `inactive:${auth.user?.user_id || "no-user"}:${auth.error || ""}`;
  }
  if (auth.error) return `error:${auth.error}`;
  if (!auth.isLoggedIn) return "signed out";
  return `signed in:${auth.user?.user_id || ""}`;
}

function Probe() {
  const auth = useAuth();
  const text = stateText(auth);
  if (auth.loading) return React.createElement("div", null, text);
  if (auth.accountInactive || auth.error) {
    return React.createElement(
      "div",
      null,
      text,
      React.createElement("button", { type: "button", onClick: auth.refresh }, "Retry"),
      React.createElement("button", { type: "button", onClick: auth.logout }, "Sign out")
    );
  }
  return React.createElement("div", null, text);
}

function RaceProbe() {
  const auth = useAuth();
  return React.createElement(
    "div",
    null,
    React.createElement("span", null, stateText(auth)),
    React.createElement("button", { type: "button", onClick: auth.refresh }, "Refresh"),
    React.createElement("button", { type: "button", onClick: auth.logout }, "Sign out")
  );
}

function stateOf(container) {
  return container.querySelector("span").textContent;
}

function findButton(container, label) {
  return [...container.querySelectorAll("button")].find((b) => b.textContent === label);
}

let mounted = [];

beforeEach(() => {
  vi.resetAllMocks();
  mounted = [];
  session.getSessionId.mockReturnValue(null);
});

afterEach(() => {
  mounted.forEach(({ unmountAll }) => unmountAll());
});

function mountProbe() {
  const harness = createMounter(Probe);
  mounted.push(harness);
  return harness;
}

function mountRaceProbe() {
  const harness = createMounter(RaceProbe);
  mounted.push(harness);
  return harness;
}

describe("useAuth — cookie-only session", () => {
  it("accepts a valid cookie-only session when browser storage has no session ID", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue({ user_id: "user-1", email: "cookie@test.com" });
    const harness = mountProbe();
    const { container } = harness.mount();

    await harness.flush();

    expect(session.getSessionId).not.toHaveBeenCalled();
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(container.textContent).toBe("signed in:user-1");
  });

  it("stays signed out and clears stale storage when the backend reports no session", async () => {
    api.getStatus.mockResolvedValue({ logged_in: false });
    const harness = mountProbe();
    const { container } = harness.mount();

    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).not.toHaveBeenCalled();
    expect(container.textContent).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();
  });

  it("stays signed out when the backend returns 401", async () => {
    api.getStatus.mockRejectedValue({ response: { status: 401 } });
    const harness = mountProbe();
    const { container } = harness.mount();

    await harness.flush();

    expect(container.textContent).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();
  });

  it("keeps the stored session ID and shows a retry state on a network error", async () => {
    api.getStatus.mockRejectedValueOnce({
      message: "Could not reach the server. Check your connection and try again.",
    });
    api.getStatus.mockResolvedValueOnce({ logged_in: true });
    api.getMe.mockResolvedValue({ user_id: "user-1", email: "cookie@test.com" });
    const harness = mountProbe();
    const { container } = harness.mount();

    await harness.flush();

    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(container.textContent).toContain("error:Could not reach the server.");
    expect(container.textContent).not.toContain("signed out");

    click(container.querySelector("button"));
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(container.textContent).toBe("signed in:user-1");
  });

  it("keeps the stored session ID on a non-auth server error", async () => {
    api.getStatus.mockRejectedValue({
      response: { status: 500 },
      message: "Request failed with status code 500",
    });
    const harness = mountProbe();
    const { container } = harness.mount();

    await harness.flush();

    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(container.textContent).toContain("error:Request failed with status code 500");
    expect(container.textContent).not.toContain("signed out");
  });

  it("treats the real /auth/me HTTP 403 path as an inactive account without clearing storage", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockRejectedValue({
      response: { status: 403 },
      message: "StrikeNova account is not active",
    });
    const harness = mountProbe();
    const { container } = harness.mount();

    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(container.textContent).toContain("inactive:no-user:StrikeNova account is not active");
    expect(container.textContent).not.toContain("signed out");
  });

  it("clears the in-memory user when an already signed-in check gets /auth/me 403", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe
      .mockResolvedValueOnce({ user_id: "user-1", email: "cookie@test.com" })
      .mockRejectedValueOnce({
        response: { status: 403 },
        message: "StrikeNova account is not active",
      });
    const harness = mountRaceProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("signed in:user-1");

    click(findButton(container, "Refresh"));
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(stateOf(container)).toBe("inactive:no-user:StrikeNova account is not active");
    expect(session.clearSessionId).not.toHaveBeenCalled();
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
    const harness = mountProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(container.textContent).toContain("inactive:no-user:StrikeNova account is not active");

    click(findButton(container, "Retry"));
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(api.getMe).toHaveBeenCalledTimes(2);
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(container.textContent).toContain("inactive:no-user:StrikeNova account is not active");

    click(findButton(container, "Retry"));
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(3);
    expect(api.getMe).toHaveBeenCalledTimes(3);
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(container.textContent).toBe("signed in:user-1");
  });

  it("keeps the error state and stored session ID when a retry fails", async () => {
    api.getStatus.mockRejectedValue({
      message: "Could not reach the server. Check your connection and try again.",
    });
    const harness = mountProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(container.textContent).toContain("error:Could not reach the server.");

    click(container.querySelector("button"));
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(container.textContent).toContain("error:Could not reach the server.");
    expect(container.textContent).not.toContain("signed out");
  });

  it("clears the auth error on logout", async () => {
    api.getStatus.mockRejectedValue({ message: "Could not reach the server." });
    api.logoutUser.mockResolvedValue({ ok: true });
    const harness = mountProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(container.textContent).toContain("error:Could not reach the server.");

    click(findButton(container, "Sign out"));
    await harness.flush();

    expect(container.textContent).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();
  });

  it("ignores a stale check that finishes after a newer check", async () => {
    const first = deferred();
    const second = deferred();
    api.getStatus
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise);
    api.getMe.mockResolvedValue({ user_id: "new-user", email: "cookie@test.com" });

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    click(findButton(container, "Refresh"));
    second.resolve({ logged_in: true });
    await harness.flush();

    expect(stateOf(container)).toBe("signed in:new-user");
    expect(session.clearSessionId).not.toHaveBeenCalled();

    first.resolve({ logged_in: false });
    await harness.flush();

    expect(stateOf(container)).toBe("signed in:new-user");
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(api.getStatus).toHaveBeenCalledTimes(2);
  });

  it("ignores an older successful check that finishes after a newer failed check", async () => {
    const first = deferred();
    const second = deferred();
    api.getStatus
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise);
    api.getMe.mockResolvedValue({ user_id: "old-user", email: "cookie@test.com" });

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    click(findButton(container, "Refresh"));
    second.reject({ message: "Could not reach the server." });
    await harness.flush();

    expect(stateOf(container)).toBe("error:Could not reach the server.");

    first.resolve({ logged_in: true });
    await harness.flush();

    expect(stateOf(container)).toBe("error:Could not reach the server.");
    expect(api.getMe).not.toHaveBeenCalled();
    expect(api.getStatus).toHaveBeenCalledTimes(2);
  });

  it("ignores an older failed check that finishes after a newer successful check", async () => {
    const first = deferred();
    const second = deferred();
    api.getStatus
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise);
    api.getMe.mockResolvedValue({ user_id: "new-user", email: "cookie@test.com" });

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    click(findButton(container, "Refresh"));
    second.resolve({ logged_in: true });
    await harness.flush();
    expect(stateOf(container)).toBe("signed in:new-user");

    first.reject({ message: "Old check failed." });
    await harness.flush();

    expect(stateOf(container)).toBe("signed in:new-user");
    expect(session.clearSessionId).not.toHaveBeenCalled();
  });

  it("does not let an older completion clear the latest loading state or set the user", async () => {
    const first = deferred();
    const second = deferred();
    api.getStatus
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise);
    api.getMe.mockResolvedValue({ user_id: "latest-user", email: "cookie@test.com" });

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    click(findButton(container, "Refresh"));
    first.resolve({ logged_in: true });
    await harness.flush();

    expect(stateOf(container)).toBe("loading");
    expect(api.getMe).not.toHaveBeenCalled();

    second.resolve({ logged_in: true });
    await harness.flush();

    expect(stateOf(container)).toBe("signed in:latest-user");
    expect(api.getStatus).toHaveBeenCalledTimes(2);
  });

  it("does not let a delayed successful /auth/status response sign in after logout", async () => {
    const pending = deferred();
    api.getStatus.mockImplementationOnce(() => pending.promise);
    api.logoutUser.mockResolvedValue({ ok: true });

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    click(findButton(container, "Sign out"));
    await harness.flush();

    expect(stateOf(container)).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();

    pending.resolve({ logged_in: true });
    await harness.flush();

    expect(stateOf(container)).toBe("signed out");
    expect(api.getMe).not.toHaveBeenCalled();
  });

  it("does not let a delayed failed check restore an old error after logout", async () => {
    const retry = deferred();
    api.getStatus
      .mockRejectedValueOnce({ message: "Could not reach the server." })
      .mockImplementationOnce(() => retry.promise);
    api.logoutUser.mockResolvedValue({ ok: true });

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("error:Could not reach the server.");

    click(findButton(container, "Refresh"));
    await harness.flush();
    expect(stateOf(container)).toBe("loading");

    click(findButton(container, "Sign out"));
    await harness.flush();
    expect(stateOf(container)).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();

    retry.reject({ message: "Could not reach the server." });
    await harness.flush();

    expect(stateOf(container)).toBe("signed out");
    expect(stateOf(container)).not.toContain("error:");
  });

  it("ignores a stale /auth/me success response after a newer check fails", async () => {
    const oldMe = deferred();
    api.getStatus
      .mockResolvedValueOnce({ logged_in: true })
      .mockRejectedValueOnce({ message: "Could not reach the server." });
    api.getMe.mockImplementationOnce(() => oldMe.promise);

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("loading");

    click(findButton(container, "Refresh"));
    await harness.flush();
    expect(stateOf(container)).toBe("error:Could not reach the server.");

    oldMe.resolve({ user_id: "old-user", email: "old@test.com" });
    await harness.flush();

    expect(stateOf(container)).toBe("error:Could not reach the server.");
    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(api.getMe).toHaveBeenCalledTimes(1);
  });

  it("ignores a stale /auth/me 401 response after a newer successful check", async () => {
    const oldMe = deferred();
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe
      .mockImplementationOnce(() => oldMe.promise)
      .mockResolvedValueOnce({ user_id: "new-user", email: "new@test.com" });

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("loading");

    click(findButton(container, "Refresh"));
    await harness.flush();
    expect(stateOf(container)).toBe("signed in:new-user");

    oldMe.reject({ response: { status: 401 } });
    await harness.flush();

    expect(stateOf(container)).toBe("signed in:new-user");
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(api.getMe).toHaveBeenCalledTimes(2);
  });

  it("blocks a refresh during pending logout and ends signed out (Scenario A)", async () => {
    const logoutPending = deferred();
    api.getStatus
      .mockResolvedValueOnce({ logged_in: true })
      .mockResolvedValue({ logged_in: true });
    api.getMe
      .mockResolvedValueOnce({ user_id: "user-1", email: "cookie@test.com" })
      .mockResolvedValue({ user_id: "resurrected-user", email: "bad@test.com" });
    api.logoutUser.mockImplementationOnce(() => logoutPending.promise);

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("signed in:user-1");

    click(findButton(container, "Sign out"));
    await harness.flush();

    click(findButton(container, "Refresh"));
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
    expect(stateOf(container)).toBe("signed in:user-1");

    logoutPending.resolve({ ok: true });
    await harness.flush();

    expect(stateOf(container)).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
  });

  it("blocks multiple refresh attempts during pending logout (Scenario C)", async () => {
    const logoutPending = deferred();
    api.getStatus
      .mockResolvedValueOnce({ logged_in: true })
      .mockResolvedValueOnce({ logged_in: true })
      .mockRejectedValueOnce({ message: "Should not run during logout." });
    api.getMe
      .mockResolvedValueOnce({ user_id: "user-1", email: "cookie@test.com" })
      .mockResolvedValue({ user_id: "resurrected-user", email: "bad@test.com" });
    api.logoutUser.mockImplementationOnce(() => logoutPending.promise);

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("signed in:user-1");

    click(findButton(container, "Sign out"));
    await harness.flush();

    click(findButton(container, "Refresh"));
    click(findButton(container, "Refresh"));
    click(findButton(container, "Refresh"));
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
    expect(stateOf(container)).toBe("signed in:user-1");

    logoutPending.resolve({ ok: true });
    await harness.flush();

    expect(stateOf(container)).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
  });

  it("allows a fresh auth check to run normally after logout completes", async () => {
    const postLogoutStatus = deferred();
    api.getStatus
      .mockResolvedValueOnce({ logged_in: true })
      .mockImplementationOnce(() => postLogoutStatus.promise);
    api.getMe
      .mockResolvedValueOnce({ user_id: "user-1", email: "cookie@test.com" })
      .mockResolvedValueOnce({ user_id: "user-2", email: "fresh@test.com" });
    api.logoutUser.mockResolvedValue({ ok: true });

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("signed in:user-1");

    click(findButton(container, "Sign out"));
    await harness.flush();
    expect(stateOf(container)).toBe("signed out");

    click(findButton(container, "Refresh"));
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(stateOf(container)).toBe("loading");

    postLogoutStatus.resolve({ logged_in: true });
    await harness.flush();

    expect(api.getMe).toHaveBeenCalledTimes(2);
    expect(stateOf(container)).toBe("signed in:user-2");
  });

  it("clears local state and releases the guard when backend logout fails", async () => {
    const logoutPending = deferred();
    const postLogoutStatus = deferred();
    api.getStatus
      .mockResolvedValueOnce({ logged_in: true })
      .mockImplementationOnce(() => postLogoutStatus.promise);
    api.getMe
      .mockResolvedValueOnce({ user_id: "user-1", email: "cookie@test.com" })
      .mockResolvedValueOnce({ user_id: "user-2", email: "fresh@test.com" });
    api.logoutUser.mockImplementationOnce(() => logoutPending.promise);

    const harness = mountRaceProbe();
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("signed in:user-1");

    click(findButton(container, "Sign out"));
    await harness.flush();

    click(findButton(container, "Refresh"));
    await harness.flush();
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);

    logoutPending.reject(new Error("network down"));
    await harness.flush();

    expect(stateOf(container)).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();

    click(findButton(container, "Refresh"));
    await harness.flush();

    expect(api.getStatus).toHaveBeenCalledTimes(2);
    expect(stateOf(container)).toBe("loading");

    postLogoutStatus.resolve({ logged_in: true });
    await harness.flush();

    expect(api.getMe).toHaveBeenCalledTimes(2);
    expect(stateOf(container)).toBe("signed in:user-2");
  });
});
