import { describe, it, expect, vi } from "vitest";
import {
  createEmailLoginFlow,
  EMAIL_LOGIN_MESSAGES,
  isEmailLoginPendingError,
} from "./emailLoginFlow";

const READY = { ready: true };
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function controlledReadiness() {
  const pending = [];
  const waitForReady = vi.fn((options) => {
    return new Promise((resolve, reject) => {
      pending.push({ options, resolve, reject });
      options?.signal?.addEventListener("abort", () => {
        const error = new Error("aborted");
        error.name = "AbortError";
        reject(error);
      });
    });
  });
  return { waitForReady, pending };
}

describe("email login flow", () => {
  it("close before the POST cancels readiness and sends no login POST", async () => {
    const readiness = controlledReadiness();
    const requestLogin = vi.fn().mockResolvedValue({ ok: true });
    const flow = createEmailLoginFlow({
      requestLogin,
      waitForReady: readiness.waitForReady,
    });

    const onSuccess = vi.fn();
    const onError = vi.fn();
    const promise = flow.start({
      email: "a@example.com",
      password: "secret",
      onSuccess,
      onError,
    });
    await flush();
    expect(readiness.waitForReady).toHaveBeenCalledTimes(1);
    expect(flow.isActive()).toBe(true);
    expect(flow.isPosted()).toBe(false);

    const closed = flow.close();
    expect(closed).toEqual({ cancelled: true, keptAlive: false });
    expect(readiness.pending[0].options.signal.aborted).toBe(true);

    const result = await promise;
    expect(result).toEqual({ status: "cancelled" });
    expect(requestLogin).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);

    // A later attempt is allowed and is not polluted by the cancelled one.
    readiness.waitForReady.mockResolvedValueOnce(READY);
    await flow.start({ email: "b@example.com", password: "secret" });
    expect(requestLogin).toHaveBeenCalledTimes(1);
  });

  it("close after the POST was dispatched keeps the request alive and hands off once", async () => {
    const login = deferred();
    const requestLogin = vi.fn(() => login.promise);
    const flow = createEmailLoginFlow({
      requestLogin,
      waitForReady: vi.fn().mockResolvedValue(READY),
    });
    const onSuccess = vi.fn();
    const onError = vi.fn();
    const onWaking = vi.fn();

    const promise = flow.start({
      email: "user@example.com",
      password: "secret",
      onWaking,
      onSuccess,
      onError,
    });
    await flush();
    expect(requestLogin).toHaveBeenCalledTimes(1);
    expect(requestLogin).toHaveBeenCalledWith("user@example.com", "secret");
    expect(flow.isPosted()).toBe(true);

    const closed = flow.close();
    expect(closed).toEqual({ cancelled: false, keptAlive: true });
    expect(flow.isActive()).toBe(true);

    login.resolve({ user: { user_id: "u1" } });
    const result = await promise;
    expect(result).toEqual({ status: "succeeded", data: { user: { user_id: "u1" } } });
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(onError).not.toHaveBeenCalled();
    expect(onWaking).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);

    // Closing again or reopening after completion cannot replay the handoff.
    flow.close();
    flow.open();
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(requestLogin).toHaveBeenCalledTimes(1);
  });

  it("suppresses UI error callbacks while hidden after dispatch", async () => {
    const login = deferred();
    const requestLogin = vi.fn(() => login.promise);
    const flow = createEmailLoginFlow({
      requestLogin,
      waitForReady: vi.fn().mockResolvedValue(READY),
    });
    const onSuccess = vi.fn();
    const onError = vi.fn();

    const promise = flow.start({
      email: "user@example.com",
      password: "secret",
      onSuccess,
      onError,
    });
    await flush();
    flow.close();
    login.reject(new Error("Invalid credentials"));
    const result = await promise;

    expect(result.status).toBe("failed");
    expect(onError).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);
  });

  it("reopening restores UI callbacks while the dispatched login is still pending", async () => {
    const login = deferred();
    const requestLogin = vi.fn(() => login.promise);
    const flow = createEmailLoginFlow({
      requestLogin,
      waitForReady: vi.fn().mockResolvedValue(READY),
    });
    const onSuccess = vi.fn();
    const onError = vi.fn();

    const promise = flow.start({
      email: "user@example.com",
      password: "secret",
      onSuccess,
      onError,
    });
    await flush();
    flow.close();
    flow.open();
    login.reject(new Error("Invalid credentials"));
    await promise;

    expect(onError).toHaveBeenCalledTimes(1);
    expect(onError.mock.calls[0][0].message).toBe("Invalid credentials");
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it("rejects overlapping login starts while an attempt is pending and never duplicates the POST", async () => {
    const login = deferred();
    const requestLogin = vi.fn(() => login.promise);
    const readiness = controlledReadiness();
    const flow = createEmailLoginFlow({
      requestLogin,
      waitForReady: readiness.waitForReady,
    });

    const first = flow.start({ email: "a@example.com", password: "secret" });
    await flush();
    readiness.pending[0].resolve(READY);
    await flush();

    expect(requestLogin).toHaveBeenCalledTimes(1);
    await expect(
      flow.start({ email: "b@example.com", password: "other" })
    ).rejects.toMatchObject({
      code: "already_pending",
      message: EMAIL_LOGIN_MESSAGES.alreadyPending,
    });
    expect(isEmailLoginPendingError(new Error("x"))).toBe(false);

    // Even after close/reopen, the pending POST blocks a second login.
    flow.close();
    flow.open();
    await expect(
      flow.start({ email: "b@example.com", password: "other" })
    ).rejects.toMatchObject({
      code: "already_pending",
      message: EMAIL_LOGIN_MESSAGES.alreadyPending,
    });
    expect(requestLogin).toHaveBeenCalledTimes(1);
    expect(readiness.waitForReady).toHaveBeenCalledTimes(1);

    login.resolve({ ok: true });
    expect((await first).status).toBe("succeeded");

    // Settling releases the slot exactly once; a later attempt sends its own
    // single POST.
    readiness.waitForReady.mockResolvedValueOnce(READY);
    requestLogin.mockResolvedValueOnce({ ok: "second" });
    const second = await flow.start({ email: "c@example.com", password: "pw" });
    expect(second).toEqual({ status: "succeeded", data: { ok: "second" } });
    expect(requestLogin).toHaveBeenCalledTimes(2);
  });

  it("a stale cancelled preflight cannot clear a newer attempt or send a POST", async () => {
    const readiness = controlledReadiness();
    const requestLogin = vi.fn().mockResolvedValue({ ok: true });
    const flow = createEmailLoginFlow({
      requestLogin,
      waitForReady: readiness.waitForReady,
    });

    const onErrorA = vi.fn();
    const onSuccessA = vi.fn();
    const onWakingB = vi.fn();
    const promiseA = flow.start({
      email: "a@example.com",
      password: "secret",
      onError: onErrorA,
      onSuccess: onSuccessA,
    });
    await flush();
    flow.close();
    expect(readiness.pending[0].options.signal.aborted).toBe(true);

    const promiseB = flow.start({
      email: "b@example.com",
      password: "secret",
      onWaking: onWakingB,
    });
    await flush();
    expect(readiness.pending).toHaveLength(2);

    // A's readiness settles late (whether resolved or rejected); it is stale.
    readiness.pending[0].resolve(READY);
    expect(await promiseA).toEqual({ status: "cancelled" });
    expect(flow.isActive()).toBe(true);
    expect(requestLogin).not.toHaveBeenCalled();
    expect(onErrorA).not.toHaveBeenCalled();
    expect(onSuccessA).not.toHaveBeenCalled();

    readiness.pending[1].options.onWaking?.();
    expect(onWakingB).toHaveBeenCalledTimes(1);
    readiness.pending[1].resolve(READY);
    const resultB = await promiseB;
    expect(resultB.status).toBe("succeeded");
    expect(requestLogin).toHaveBeenCalledTimes(1);
    expect(requestLogin).toHaveBeenCalledWith("b@example.com", "secret");
  });

  it("does not dispatch the POST if the modal closes while readiness is resolving", async () => {
    const readiness = controlledReadiness();
    const requestLogin = vi.fn().mockResolvedValue({ ok: true });
    const flow = createEmailLoginFlow({
      requestLogin,
      waitForReady: readiness.waitForReady,
    });
    let isOpen = true;
    const promise = flow.start({
      email: "a@example.com",
      password: "secret",
      shouldDispatch: () => isOpen,
    });
    await flush();
    // Close requested synchronously (before any effect/render), then the
    // already-resolving readiness promise settles.
    isOpen = false;
    readiness.pending[0].resolve(READY);
    expect(await promise).toEqual({ status: "cancelled" });
    expect(requestLogin).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);
  });

  it("reports readiness failure before dispatch without sending a POST or replaying", async () => {
    const readinessError = new Error("The server is still starting. Please try again in a moment.");
    readinessError.code = "cold_start_timeout";
    const requestLogin = vi.fn();
    const flow = createEmailLoginFlow({
      requestLogin,
      waitForReady: vi.fn().mockRejectedValue(readinessError),
    });
    const onError = vi.fn();
    const onSuccess = vi.fn();

    const result = await flow.start({
      email: "a@example.com",
      password: "secret",
      onError,
      onSuccess,
    });

    expect(result).toEqual({ status: "failed", error: readinessError });
    expect(onError).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledWith(readinessError);
    expect(onSuccess).not.toHaveBeenCalled();
    expect(requestLogin).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);
  });

  it("a posted failure is reported once, left to manual retry, and releases ownership", async () => {
    const failure = new Error("Invalid credentials");
    const requestLogin = vi.fn().mockRejectedValue(failure);
    const flow = createEmailLoginFlow({
      requestLogin,
      waitForReady: vi.fn().mockResolvedValue(READY),
    });
    const onError = vi.fn();
    const onSuccess = vi.fn();

    const result = await flow.start({
      email: "a@example.com",
      password: "secret",
      onError,
      onSuccess,
    });

    expect(result).toEqual({ status: "failed", error: failure });
    expect(requestLogin).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledTimes(1);
    expect(onSuccess).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);
  });
});
