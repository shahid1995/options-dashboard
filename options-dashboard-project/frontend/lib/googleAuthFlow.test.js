import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  GOOGLE_AUTH_ENDPOINT,
  GOOGLE_AUTH_MESSAGES,
  buildGoogleAuthUrl,
  createGoogleAuthFlow,
  isAuthFlowCancelled,
} from "./googleAuthFlow";
import { createReadinessCoordinator } from "./backendReadiness";
import { createCancellationRegistry } from "./cancellationRegistry";

const CLIENT_ID = "test-client-id.apps.googleusercontent.com";
const ORIGIN = "https://strikenova.example";
const STATE_PAYLOAD = { state: "signed-state-123", nonce: "nonce-abc" };
const READY = { ready: true };
const UNAVAILABLE = (status = 503) => ({
  ready: false,
  retryable: true,
  status,
  reason: "unavailable",
});

const settle = (promise) =>
  promise.then(
    (value) => ({ ok: true, value }),
    (error) => ({ ok: false, error })
  );

function makeFlow(overrides = {}) {
  const requestState = vi.fn().mockResolvedValue(STATE_PAYLOAD);
  const navigate = vi.fn();
  const waitForReady = vi.fn().mockResolvedValue(READY);
  const flow = createGoogleAuthFlow({
    clientId: CLIENT_ID,
    requestState,
    navigate,
    waitForReady,
    getOrigin: () => ORIGIN,
    ...overrides,
  });
  return { flow, requestState, navigate, waitForReady };
}

describe("buildGoogleAuthUrl", () => {
  it("builds the existing Google redirect contract with state and nonce", () => {
    const url = new URL(
      buildGoogleAuthUrl({
        clientId: CLIENT_ID,
        state: "s-1",
        nonce: "n-1",
        redirectUri: ORIGIN,
      })
    );
    expect(`${url.origin}${url.pathname}`).toBe(GOOGLE_AUTH_ENDPOINT);
    expect(url.origin).toBe("https://accounts.google.com");
    expect(url.pathname).toBe("/o/oauth2/v2/auth");
    expect(url.searchParams.get("client_id")).toBe(CLIENT_ID);
    expect(url.searchParams.get("redirect_uri")).toBe(ORIGIN);
    expect(url.searchParams.get("response_type")).toBe("id_token");
    expect(url.searchParams.get("scope")).toBe("openid email profile");
    expect(url.searchParams.get("state")).toBe("s-1");
    expect(url.searchParams.get("nonce")).toBe("n-1");
    expect(url.searchParams.get("prompt")).toBe("select_account");
  });
});

describe("Google flow — configuration", () => {
  it("reports the missing client id message and makes no requests", async () => {
    const { flow, requestState, navigate, waitForReady } = makeFlow({ clientId: "" });

    const result = await settle(flow.start());

    expect(result.ok).toBe(false);
    expect(result.error.message).toBe("Google Sign-In not configured.");
    expect(result.error.code).toBe("not_configured");
    expect(waitForReady).not.toHaveBeenCalled();
    expect(requestState).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe("Google flow — ready immediately", () => {
  it("waits for readiness, posts state exactly once, and redirects with state/nonce", async () => {
    const { flow, requestState, navigate, waitForReady } = makeFlow();
    const onWaking = vi.fn();
    const phases = [];

    const result = await flow.start({ onWaking, onPhase: (p) => phases.push(p) });

    expect(result.status).toBe("redirecting");
    expect(waitForReady).toHaveBeenCalledTimes(1);
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(requestState).toHaveBeenCalledWith();
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(onWaking).not.toHaveBeenCalled();
    expect(phases).toEqual(["checking", "initializing", "redirecting"]);

    const url = new URL(navigate.mock.calls[0][0]);
    expect(`${url.origin}${url.pathname}`).toBe(GOOGLE_AUTH_ENDPOINT);
    expect(url.searchParams.get("client_id")).toBe(CLIENT_ID);
    expect(url.searchParams.get("redirect_uri")).toBe(ORIGIN);
    expect(url.searchParams.get("response_type")).toBe("id_token");
    expect(url.searchParams.get("scope")).toBe("openid email profile");
    expect(url.searchParams.get("state")).toBe(STATE_PAYLOAD.state);
    expect(url.searchParams.get("nonce")).toBe(STATE_PAYLOAD.nonce);
    expect(url.searchParams.get("prompt")).toBe("select_account");
  });

  it("surfaces a malformed state response without redirecting", async () => {
    const { flow, navigate } = makeFlow({
      requestState: vi.fn().mockResolvedValue({ state: "s-1" }),
    });
    const result = await settle(flow.start());
    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("invalid_state_response");
    expect(result.error.message).toBe(GOOGLE_AUTH_MESSAGES.initializeFailed);
    expect(navigate).not.toHaveBeenCalled();
  });

  it("does not replay the state POST when navigation throws", async () => {
    const navigate = vi.fn(() => {
      throw new Error("navigation blocked");
    });
    const { flow, requestState } = makeFlow({ navigate });
    const result = await settle(flow.start());
    expect(result.ok).toBe(false);
    expect(result.error.message).toBe("navigation blocked");
    expect(requestState).toHaveBeenCalledTimes(1);
  });
});

describe("Google flow — cold start with bounded readiness retry", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-22T00:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows waking while the backend starts, then posts state once and redirects", async () => {
    const pending = [];
    const probe = vi.fn(() => new Promise((resolve) => pending.push(resolve)));
    const coordinator = createReadinessCoordinator({ probe });
    const { flow, requestState, navigate } = makeFlow({
      waitForReady: (opts) => coordinator.wait(opts),
    });
    const onWaking = vi.fn();
    const phases = [];

    const outcome = settle(flow.start({ onWaking, onPhase: (p) => phases.push(p) }));
    await vi.advanceTimersByTimeAsync(0);
    expect(probe).toHaveBeenCalledTimes(1);
    expect(onWaking).not.toHaveBeenCalled();
    expect(requestState).not.toHaveBeenCalled();

    pending.shift()(UNAVAILABLE(503));
    await vi.advanceTimersByTimeAsync(0);
    expect(onWaking).toHaveBeenCalledTimes(1);
    expect(phases).toEqual(["checking", "waking"]);
    expect(requestState).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1000);
    expect(probe).toHaveBeenCalledTimes(2);
    pending.shift()(READY);
    await vi.advanceTimersByTimeAsync(0);

    const result = await outcome;
    expect(result.ok).toBe(true);
    expect(onWaking).toHaveBeenCalledTimes(1);
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(new URL(navigate.mock.calls[0][0]).searchParams.get("state")).toBe(
      STATE_PAYLOAD.state
    );
    expect(phases).toEqual(["checking", "waking", "initializing", "redirecting"]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("posts state exactly once even after several failed readiness probes", async () => {
    const answers = [UNAVAILABLE(502), UNAVAILABLE(503), UNAVAILABLE(504), READY];
    const probe = vi.fn(async () => answers.shift());
    const coordinator = createReadinessCoordinator({ probe });
    const { flow, requestState, navigate } = makeFlow({
      waitForReady: (opts) => coordinator.wait(opts),
    });

    const outcome = settle(flow.start());
    await vi.advanceTimersByTimeAsync(1000);
    await vi.advanceTimersByTimeAsync(2000);
    await vi.advanceTimersByTimeAsync(4000);

    const result = await outcome;
    expect(result.ok).toBe(true);
    expect(probe).toHaveBeenCalledTimes(4);
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).toHaveBeenCalledTimes(1);
  });

  it("fails with a cold-start error after the budget, calls no state POST, and allows manual retry", async () => {
    let ready = false;
    const probe = vi.fn(async () => (ready ? READY : UNAVAILABLE(503)));
    const coordinator = createReadinessCoordinator({ probe });
    const { flow, requestState, navigate } = makeFlow({
      waitForReady: (opts) => coordinator.wait(opts),
    });
    const onWaking = vi.fn();

    const first = settle(flow.start({ onWaking }));
    await vi.advanceTimersByTimeAsync(91000);
    const failed = await first;

    expect(failed.ok).toBe(false);
    expect(failed.error.code).toBe("cold_start_timeout");
    expect(failed.error.message).toBe("The server is still starting. Please try again in a moment.");
    expect(onWaking).toHaveBeenCalledTimes(1);
    expect(requestState).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);

    // Manual retry: the user clicks again once the backend is up.
    ready = true;
    const retried = await flow.start();
    expect(retried.status).toBe("redirecting");
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("surfaces a non-retryable readiness HTTP error without waking or posting state", async () => {
    const probe = vi.fn(async () => ({
      ready: false,
      retryable: false,
      status: 401,
      reason: "http_error",
      message: "Server readiness check failed (HTTP 401).",
    }));
    const coordinator = createReadinessCoordinator({ probe });
    const { flow, requestState, navigate } = makeFlow({
      waitForReady: (opts) => coordinator.wait(opts),
    });
    const onWaking = vi.fn();

    const result = await settle(flow.start({ onWaking }));

    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("http_error");
    expect(result.error.status).toBe(401);
    expect(result.error.message).not.toMatch(/could not reach|network/i);
    expect(onWaking).not.toHaveBeenCalled();
    expect(probe).toHaveBeenCalledTimes(1);
    expect(requestState).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("Google flow — auth POSTs are never replayed", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-22T00:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("does not retry a network-failed state POST, and never retries it in the background", async () => {
    const requestState = vi.fn().mockRejectedValueOnce(new Error("Network Error"));
    const { flow, navigate, waitForReady } = makeFlow({ requestState });
    const onWaking = vi.fn();

    const first = await settle(flow.start({ onWaking }));
    expect(first.ok).toBe(false);
    expect(first.error.code).toBe("state_request_network_error");
    expect(first.error.message).toBe(GOOGLE_AUTH_MESSAGES.networkFailed);
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).not.toHaveBeenCalled();
    expect(waitForReady).toHaveBeenCalledTimes(1);

    // A long wait changes nothing: no automatic replay of the auth POST.
    await vi.advanceTimersByTimeAsync(300000);
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).not.toHaveBeenCalled();

    // Only a new user click starts a new attempt.
    requestState.mockResolvedValueOnce(STATE_PAYLOAD);
    const second = await flow.start();
    expect(second.status).toBe("redirecting");
    expect(requestState).toHaveBeenCalledTimes(2);
    expect(navigate).toHaveBeenCalledTimes(1);
  });

  it("surfaces a genuine HTTP error from the state POST without masking it as a network error", async () => {
    const httpError = Object.assign(new Error("Request failed with status code 401"), {
      response: { status: 401, data: { detail: "Google OAuth is not configured on the server" } },
    });
    const requestState = vi.fn().mockRejectedValue(httpError);
    const { flow, navigate } = makeFlow({ requestState });

    const result = await settle(flow.start());

    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("state_request_http_error");
    expect(result.error.status).toBe(401);
    expect(result.error.message).toBe("Google OAuth is not configured on the server");
    expect(result.error.message).not.toBe(GOOGLE_AUTH_MESSAGES.networkFailed);
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(120000);
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).not.toHaveBeenCalled();
  });

  it("uses an HTTP-specific message when the backend error has no detail", async () => {
    const requestState = vi
      .fn()
      .mockRejectedValue(Object.assign(new Error("boom"), { response: { status: 500, data: {} } }));
    const { flow, navigate } = makeFlow({ requestState });

    const result = await settle(flow.start());
    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("state_request_http_error");
    expect(result.error.status).toBe(500);
    expect(result.error.message).toContain("HTTP 500");
    expect(result.error.message).not.toMatch(/could not reach/i);
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe("Google flow — concurrent clicks and cancellation", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-22T00:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("dedupes concurrent clicks into one readiness wait and one state POST", async () => {
    let releaseReady;
    const waitForReady = vi.fn(
      () =>
        new Promise((resolve) => {
          releaseReady = resolve;
        })
    );
    const { flow, requestState, navigate } = makeFlow({ waitForReady });

    const promise1 = flow.start();
    const promise2 = flow.start();
    const promise3 = flow.start();
    expect(promise2).toBe(promise1);
    expect(promise3).toBe(promise1);
    expect(waitForReady).toHaveBeenCalledTimes(1);
    expect(requestState).not.toHaveBeenCalled();

    releaseReady(READY);
    const [r1, r2, r3] = await Promise.all([promise1, promise2, promise3]);

    expect(r1.status).toBe("redirecting");
    expect(r2).toBe(r1);
    expect(r3).toBe(r1);
    expect(waitForReady).toHaveBeenCalledTimes(1);
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).toHaveBeenCalledTimes(1);
  });

  it("dedupes clicks while the state POST is already in flight", async () => {
    let releaseState;
    const requestState = vi.fn(
      () =>
        new Promise((resolve) => {
          releaseState = resolve;
        })
    );
    const { flow, navigate } = makeFlow({ requestState });

    const p1 = flow.start();
    await vi.advanceTimersByTimeAsync(0);
    expect(requestState).toHaveBeenCalledTimes(1);

    const p2 = flow.start();
    expect(p2).toBe(p1);
    releaseState(STATE_PAYLOAD);
    await Promise.all([p1, p2]);

    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).toHaveBeenCalledTimes(1);
  });

  it("cancels during cold-start readiness: stops polling, suppresses state POST, navigation and callbacks", async () => {
    const pending = [];
    const probe = vi.fn(() => new Promise((resolve) => pending.push(resolve)));
    const coordinator = createReadinessCoordinator({ probe });
    const { flow, requestState, navigate } = makeFlow({
      waitForReady: (opts) => coordinator.wait(opts),
    });
    const onWaking = vi.fn();
    const onPhase = vi.fn();

    const outcome = settle(flow.start({ onWaking, onPhase }));
    await vi.advanceTimersByTimeAsync(0);
    pending.shift()(UNAVAILABLE(503));
    await vi.advanceTimersByTimeAsync(0);
    expect(onWaking).toHaveBeenCalledTimes(1);
    expect(onPhase.mock.calls.map((c) => c[0])).toEqual(["checking", "waking"]);

    // Unmount/close while the loop is sleeping between probes.
    flow.cancel();
    const result = await outcome;
    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("cancelled");
    expect(isAuthFlowCancelled(result.error)).toBe(true);

    const phasesAtCancel = onPhase.mock.calls.length;
    await vi.advanceTimersByTimeAsync(150000);
    expect(probe).toHaveBeenCalledTimes(1);
    expect(requestState).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    expect(onWaking).toHaveBeenCalledTimes(1);
    expect(onPhase.mock.calls.length).toBe(phasesAtCancel);
    expect(vi.getTimerCount()).toBe(0);
    expect(flow.isActive()).toBe(false);
  });

  it("cancels while the state POST is in flight: no redirect and no late state updates", async () => {
    let releaseState;
    const requestState = vi.fn(
      () =>
        new Promise((resolve) => {
          releaseState = resolve;
        })
    );
    const { flow, navigate } = makeFlow({ requestState });
    const onPhase = vi.fn();

    const outcome = settle(flow.start({ onPhase }));
    await vi.advanceTimersByTimeAsync(0);
    expect(requestState).toHaveBeenCalledTimes(1);
    const phasesBeforeCancel = onPhase.mock.calls.length;

    flow.cancel();
    releaseState(STATE_PAYLOAD);
    await vi.advanceTimersByTimeAsync(0);

    const result = await outcome;
    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("cancelled");
    expect(navigate).not.toHaveBeenCalled();
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(onPhase.mock.calls.length).toBe(phasesBeforeCancel);
  });

  it("cancel is safe when idle, and a disposed controller refuses to start", async () => {
    const { flow, waitForReady, requestState, navigate } = makeFlow();
    expect(() => flow.cancel()).not.toThrow();

    flow.dispose();
    const result = await settle(flow.start());
    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("cancelled");
    expect(waitForReady).not.toHaveBeenCalled();
    expect(requestState).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("a cancel followed by a fresh click starts a new attempt (manual retry)", async () => {
    let releaseReady;
    const waitForReady = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            releaseReady = resolve;
          })
      )
      .mockResolvedValue(READY);
    const { flow, requestState, navigate } = makeFlow({ waitForReady });

    const first = settle(flow.start());
    await vi.advanceTimersByTimeAsync(0);
    flow.cancel();
    releaseReady(READY);
    const cancelled = await first;
    expect(cancelled.ok).toBe(false);
    expect(cancelled.error.code).toBe("cancelled");
    expect(requestState).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();

    const second = await flow.start();
    expect(second.status).toBe("redirecting");
    expect(waitForReady).toHaveBeenCalledTimes(2);
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).toHaveBeenCalledTimes(1);
  });
});

describe("Google flow — synchronous modal-close cancellation", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-22T00:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("close while readiness is pending suppresses the state POST, navigation and callbacks", async () => {
    let releaseReady;
    const waitForReady = vi.fn(
      () =>
        new Promise((resolve) => {
          releaseReady = resolve;
        })
    );
    const { flow, requestState, navigate } = makeFlow({ waitForReady });
    const registry = createCancellationRegistry();
    const unregister = registry.register(() => flow.cancel());
    const onWaking = vi.fn();
    const onPhase = vi.fn();

    const outcome = settle(flow.start({ onWaking, onPhase }));
    await vi.advanceTimersByTimeAsync(0);
    const phasesAtCancel = onPhase.mock.calls.length;

    // The parent close path cancels synchronously through the registry.
    expect(registry.cancel()).toBe(true);
    releaseReady(READY);
    await vi.advanceTimersByTimeAsync(0);

    const result = await outcome;
    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("cancelled");
    expect(requestState).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    expect(onWaking).not.toHaveBeenCalled();
    expect(onPhase.mock.calls.length).toBe(phasesAtCancel);
    unregister();
    expect(registry.isRegistered()).toBe(false);
  });

  it("close immediately after readiness resolves wins before the continuation runs", async () => {
    let releaseReady;
    const waitForReady = vi.fn(
      () =>
        new Promise((resolve) => {
          releaseReady = resolve;
        })
    );
    const { flow, requestState, navigate } = makeFlow({ waitForReady });
    const registry = createCancellationRegistry();
    registry.register(() => flow.cancel());
    const onPhase = vi.fn();

    const outcome = settle(flow.start({ onPhase }));
    await vi.advanceTimersByTimeAsync(0);
    const phasesAtCancel = onPhase.mock.calls.length;

    // Adjacent scheduling steps: resolve readiness, then close in the same
    // synchronous block before the awaiting continuation can run.
    releaseReady(READY);
    registry.cancel();
    await vi.advanceTimersByTimeAsync(0);

    const result = await outcome;
    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("cancelled");
    expect(requestState).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    expect(onPhase.mock.calls.length).toBe(phasesAtCancel);
  });

  it("close after the state POST is dispatched prevents navigation and never replays the POST", async () => {
    let releaseState;
    const requestState = vi.fn(
      () =>
        new Promise((resolve) => {
          releaseState = resolve;
        })
    );
    const { flow, navigate } = makeFlow({ requestState });
    const registry = createCancellationRegistry();
    registry.register(() => flow.cancel());
    const onPhase = vi.fn();

    const outcome = settle(flow.start({ onPhase }));
    await vi.advanceTimersByTimeAsync(0);
    expect(requestState).toHaveBeenCalledTimes(1);
    const phasesAtCancel = onPhase.mock.calls.length;

    registry.cancel();
    releaseState(STATE_PAYLOAD);
    await vi.advanceTimersByTimeAsync(0);

    const result = await outcome;
    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("cancelled");
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).not.toHaveBeenCalled();
    expect(onPhase.mock.calls.length).toBe(phasesAtCancel);
  });

  it("close while readiness is pending, then reopen and start a fresh flow that posts state once", async () => {
    let releaseFirstReady;
    const waitForReady = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            releaseFirstReady = resolve;
          })
      )
      .mockResolvedValue(READY);
    const { flow, requestState, navigate } = makeFlow({ waitForReady });
    const registry = createCancellationRegistry();
    registry.register(() => flow.cancel());

    const first = settle(flow.start());
    await vi.advanceTimersByTimeAsync(0);
    registry.cancel();
    releaseFirstReady(READY);
    const cancelled = await first;
    expect(cancelled.ok).toBe(false);
    expect(cancelled.error.code).toBe("cancelled");
    expect(requestState).not.toHaveBeenCalled();

    // Reopen: the same controller accepts a new attempt after cancellation.
    const second = await flow.start();
    expect(second.status).toBe("redirecting");
    expect(waitForReady).toHaveBeenCalledTimes(2);
    expect(requestState).toHaveBeenCalledTimes(1);
    expect(navigate).toHaveBeenCalledTimes(1);
  });
});
