// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, click } from "@/test/appTestUtils";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

// A valid session cookie may exist while browser storage has no session ID.
// getSessionId always returns null here to model that cookie-only session.
vi.mock("./session", async () => (await import("@/test/authMocks")).cookieSessionMock());
vi.mock("./api", async () => (await import("@/test/authMocks")).authApiMock());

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
    return `inactive:${auth.user?.user_id || "no-user"}:${auth.error || auth.sessionError || ""}`;
  }
  const sessionErr = auth.sessionError || auth.error;
  if (sessionErr) return `error:${sessionErr}`;
  if (auth.logoutError) return `signed in:${auth.user?.user_id || ""}:logout-error:${auth.logoutError}`;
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

function LoginRaceProbe() {
  const auth = useAuth();
  return React.createElement(
    "div",
    null,
    React.createElement("span", null, stateText(auth)),
    React.createElement(
      "button",
      { type: "button", onClick: () => auth.login("user@test.com", "password").catch(() => {}) },
      "Email login"
    ),
    React.createElement(
      "button",
      { type: "button", onClick: () => auth.loginWithGoogle("google-id-token").catch(() => {}) },
      "Google login"
    ),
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

const USER_1 = { user_id: "user-1", email: "cookie@test.com" };
const USER_2 = { user_id: "user-2", email: "fresh@test.com" };
const RESURRECTED_USER = { user_id: "resurrected-user", email: "bad@test.com" };

function mockPendingChecks(first, second) {
  api.getStatus
    .mockImplementationOnce(() => first.promise)
    .mockImplementationOnce(() => second.promise);
}

function startRace(user) {
  if (user) api.getMe.mockResolvedValue({ ...user, email: "cookie@test.com" });
  const harness = mountRaceProbe();
  const { container } = harness.mount();
  click(findButton(container, "Refresh"));
  return { harness, container };
}

async function clickAndFlush(harness, container, label, times = 1) {
  for (let i = 0; i < times; i += 1) click(findButton(container, label));
  await harness.flush();
}

async function mountSignedInRace() {
  const harness = mountRaceProbe();
  const { container } = harness.mount();
  await harness.flush();
  expect(stateOf(container)).toBe("signed in:user-1");
  return { harness, container };
}

async function runPendingLogoutScenario(refreshCount) {
  const logoutPending = deferred();
  api.getStatus
    .mockResolvedValueOnce({ logged_in: true })
    .mockResolvedValue({ logged_in: true });
  api.getMe
    .mockResolvedValueOnce(USER_1)
    .mockResolvedValue(RESURRECTED_USER);
  api.logoutUser.mockImplementationOnce(() => logoutPending.promise);

  const { harness, container } = await mountSignedInRace();
  await clickAndFlush(harness, container, "Sign out");
  await clickAndFlush(harness, container, "Refresh", refreshCount);

  expect(api.getStatus).toHaveBeenCalledTimes(1);
  expect(api.getMe).toHaveBeenCalledTimes(1);
  expect(stateOf(container)).toBe("signed in:user-1");

  logoutPending.resolve({ ok: true });
  await harness.flush();

  expect(stateOf(container)).toBe("signed out");
  expect(session.clearSessionId).toHaveBeenCalled();
  expect(api.getStatus).toHaveBeenCalledTimes(1);
  expect(api.getMe).toHaveBeenCalledTimes(1);
}

function mockPostLogoutCheck(postLogoutStatus) {
  api.getStatus
    .mockResolvedValueOnce({ logged_in: true })
    .mockImplementationOnce(() => postLogoutStatus.promise);
  api.getMe.mockResolvedValueOnce(USER_1).mockResolvedValueOnce(USER_2);
}

async function finishPostLogoutCheck(harness, container, postLogoutStatus) {
  await clickAndFlush(harness, container, "Refresh");
  expect(api.getStatus).toHaveBeenCalledTimes(2);
  expect(stateOf(container)).toBe("loading");
  postLogoutStatus.resolve({ logged_in: true });
  await harness.flush();
  expect(api.getMe).toHaveBeenCalledTimes(2);
  expect(stateOf(container)).toBe("signed in:user-2");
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
    mockPendingChecks(first, second);
    const { harness, container } = startRace({ user_id: "new-user" });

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
    mockPendingChecks(first, second);
    const { harness, container } = startRace({ user_id: "old-user" });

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
    mockPendingChecks(first, second);
    const { harness, container } = startRace({ user_id: "new-user" });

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
    mockPendingChecks(first, second);
    const { harness, container } = startRace({ user_id: "latest-user" });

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
    await runPendingLogoutScenario(1);
  });

  it("blocks multiple refresh attempts during pending logout (Scenario C)", async () => {
    await runPendingLogoutScenario(3);
  });

  it("allows a fresh auth check to run normally after logout completes", async () => {
    const postLogoutStatus = deferred();
    mockPostLogoutCheck(postLogoutStatus);
    api.logoutUser.mockResolvedValue({ ok: true });
    const { harness, container } = await mountSignedInRace();

    await clickAndFlush(harness, container, "Sign out");
    expect(stateOf(container)).toBe("signed out");
    await finishPostLogoutCheck(harness, container, postLogoutStatus);
  });

  it("preserves authentication state and session transport when backend logout fails (network error)", async () => {
    const logoutPending = deferred();
    const postLogoutStatus = deferred();
    mockPostLogoutCheck(postLogoutStatus);
    api.logoutUser.mockImplementationOnce(() => logoutPending.promise);
    const { harness, container } = await mountSignedInRace();

    await clickAndFlush(harness, container, "Sign out");
    await clickAndFlush(harness, container, "Refresh");
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);

    logoutPending.reject(new Error("network down"));
    await harness.flush();
    expect(stateOf(container)).toBe("signed in:user-1:logout-error:network down");
    expect(session.clearSessionId).not.toHaveBeenCalled();

    await finishPostLogoutCheck(harness, container, postLogoutStatus);
  });

  it("treats HTTP 401 during logout as already signed out and clears local state", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue(USER_1);
    api.logoutUser.mockRejectedValueOnce({
      response: { status: 401, data: { detail: "Not logged in" } },
      message: "Request failed with status code 401",
    });
    const { harness, container } = await mountSignedInRace();

    await clickAndFlush(harness, container, "Sign out");
    expect(stateOf(container)).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();
  });

  it("retries logout without X-Session-Id after 401 and clears state when the cookie session is valid", async () => {
    session.getSessionId.mockReturnValue("stored-session-id");
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue(USER_1);
    api.logoutUser.mockImplementation((config) => {
      if (config && config.skipSessionHeader) return Promise.resolve({ ok: true });
      return Promise.reject({
        response: { status: 401, data: { detail: "Not logged in" } },
        message: "Request failed with status code 401",
      });
    });
    const { harness, container } = await mountSignedInRace();

    await clickAndFlush(harness, container, "Sign out");
    expect(stateOf(container)).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();
    expect(api.logoutUser).toHaveBeenCalledWith({ skipSessionHeader: true });
  });

  it("clears stale local state when cookie-only logout also returns 401", async () => {
    session.getSessionId.mockReturnValue("stored-session-id");
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue(USER_1);
    api.logoutUser.mockRejectedValue({
      response: { status: 401, data: { detail: "Not logged in" } },
      message: "Request failed with status code 401",
    });
    const { harness, container } = await mountSignedInRace();

    await clickAndFlush(harness, container, "Sign out");
    expect(stateOf(container)).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();
  });

  it("preserves authentication state on HTTP 403 during logout and surfaces a distinct logout error", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue(USER_1);
    api.logoutUser.mockRejectedValueOnce({
      response: { status: 403, data: { detail: "Forbidden" } },
      message: "Request failed with status code 403",
    });
    const { harness, container } = await mountSignedInRace();

    await clickAndFlush(harness, container, "Sign out");
    expect(stateOf(container)).toBe("signed in:user-1:logout-error:Forbidden");
    expect(session.clearSessionId).not.toHaveBeenCalled();
  });

  it("preserves authentication state on HTTP 5xx during logout and surfaces a distinct logout error", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue(USER_1);
    api.logoutUser.mockRejectedValueOnce({
      response: { status: 500, data: { detail: "Internal Server Error" } },
      message: "Request failed with status code 500",
    });
    const { harness, container } = await mountSignedInRace();

    await clickAndFlush(harness, container, "Sign out");
    expect(stateOf(container)).toBe("signed in:user-1:logout-error:Internal Server Error");
    expect(session.clearSessionId).not.toHaveBeenCalled();
  });

  it("clears the authenticated user and stored session transport on successful logout", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue(USER_1);
    api.logoutUser.mockResolvedValue({ ok: true });
    const { harness, container } = await mountSignedInRace();

    await clickAndFlush(harness, container, "Sign out");
    expect(stateOf(container)).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();
    expect(api.getStatus).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
  });

  it("releases the logout guard after a failed logout so a retry can succeed", async () => {
    api.getStatus.mockResolvedValue({ logged_in: true });
    api.getMe.mockResolvedValue(USER_1);
    api.logoutUser
      .mockRejectedValueOnce({
        response: { status: 500, data: { detail: "boom" } },
        message: "Request failed with status code 500",
      })
      .mockResolvedValueOnce({ ok: true });
    const { harness, container } = await mountSignedInRace();

    await clickAndFlush(harness, container, "Sign out");
    expect(stateOf(container)).toBe("signed in:user-1:logout-error:boom");

    await clickAndFlush(harness, container, "Sign out");
    expect(stateOf(container)).toBe("signed out");
    expect(session.clearSessionId).toHaveBeenCalled();
  });
});

describe("useAuth — login and logout concurrency", () => {
  it("keeps an email login that succeeds before an older status response returns logged_in:false", async () => {
    const pendingStatus = deferred();
    api.getStatus.mockImplementationOnce(() => pendingStatus.promise);
    api.loginEmail.mockResolvedValue({
      session_id: "sid-email",
      user: { user_id: "email-user", email: "email@test.com" },
    });
    const harness = createMounter(LoginRaceProbe);
    mounted.push(harness);
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("loading");
    click(findButton(container, "Email login"));
    await harness.flush();

    expect(stateOf(container)).toBe("signed in:email-user");
    expect(session.setSessionId).toHaveBeenCalledWith("sid-email");

    pendingStatus.resolve({ logged_in: false });
    await harness.flush();

    expect(stateOf(container)).toBe("signed in:email-user");
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(api.getMe).not.toHaveBeenCalled();
  });

  it("keeps a Google login that succeeds before an older status response", async () => {
    const pendingStatus = deferred();
    api.getStatus.mockImplementationOnce(() => pendingStatus.promise);
    api.loginGoogle.mockResolvedValue({
      session_id: "sid-google",
      user: { user_id: "google-user", email: "google@test.com" },
    });
    const harness = createMounter(LoginRaceProbe);
    mounted.push(harness);
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("loading");
    click(findButton(container, "Google login"));
    await harness.flush();

    expect(stateOf(container)).toBe("signed in:google-user");
    expect(session.setSessionId).toHaveBeenCalledWith("sid-google");

    pendingStatus.resolve({ logged_in: false });
    await harness.flush();

    expect(stateOf(container)).toBe("signed in:google-user");
    expect(session.clearSessionId).not.toHaveBeenCalled();
    expect(api.getMe).not.toHaveBeenCalled();
  });

  it("settles loading and shows the logout error when logout fails during a pending status refresh", async () => {
    api.getStatus.mockResolvedValueOnce({ logged_in: true });
    api.getMe.mockResolvedValueOnce(USER_1);
    const pendingRefresh = deferred();
    api.getStatus.mockImplementationOnce(() => pendingRefresh.promise);
    api.logoutUser.mockRejectedValueOnce(new Error("network down"));
    const harness = createMounter(RaceProbe);
    mounted.push(harness);
    const { container } = harness.mount();

    await harness.flush();
    expect(stateOf(container)).toBe("signed in:user-1");

    click(findButton(container, "Refresh"));
    await harness.flush();
    expect(stateOf(container)).toBe("loading");

    click(findButton(container, "Sign out"));
    await harness.flush();

    // The failure path must clear loading and preserve authenticated state.
    expect(stateOf(container)).toBe("signed in:user-1:logout-error:network down");
    expect(session.clearSessionId).not.toHaveBeenCalled();

    // An obsolete status refresh cannot overwrite the state after logout failed.
    pendingRefresh.resolve({ logged_in: false });
    await harness.flush();
    expect(stateOf(container)).toBe("signed in:user-1:logout-error:network down");
    expect(session.clearSessionId).not.toHaveBeenCalled();
  });
});
