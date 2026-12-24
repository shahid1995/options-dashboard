import { describe, it, expect, vi } from "vitest";
import {
  createResetPasswordFlow,
  resetPasswordErrorMessage,
  PASSWORD_RESET_TTL_MINUTES,
  RESET_PASSWORD_MESSAGES,
} from "./resetPasswordFlow";
import { BackendReadinessError } from "./backendReadiness";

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

function httpError(status, detail) {
  const error = new Error(detail || `HTTP ${status}`);
  error.response = { status, data: detail ? { detail } : {} };
  return error;
}

describe("reset password flow", () => {
  it("a superseded submission settling late cannot clear or overwrite the newer submission", async () => {
    const readiness = controlledReadiness();
    const requestReset = vi.fn().mockResolvedValue({ ok: true });
    const flow = createResetPasswordFlow({
      requestReset,
      waitForReady: readiness.waitForReady,
    });

    // UI state that callbacks from the flow are allowed to mutate.
    const ui = { waking: false, loading: false };
    const callbacks = {
      onWaking: () => {
        ui.waking = true;
      },
      onSuccess: () => {
        ui.waking = false;
        ui.loading = false;
      },
      onError: () => {
        ui.waking = false;
        ui.loading = false;
      },
    };

    // Submission A is stuck in readiness.
    const promiseA = flow.start({
      token: "tok-a",
      newPassword: "PasswordA1!",
      ...callbacks,
    });
    await flush();
    expect(flow.isActive()).toBe(true);
    expect(readiness.pending).toHaveLength(1);

    // Submission B supersedes A.
    ui.loading = true;
    const promiseB = flow.start({
      token: "tok-b",
      newPassword: "PasswordB1!",
      ...callbacks,
    });
    await flush();
    expect(readiness.pending[0].options.signal.aborted).toBe(true);
    expect(readiness.pending).toHaveLength(2);

    // B starts waking.
    readiness.pending[1].options.onWaking?.();
    expect(ui).toEqual({ waking: true, loading: true });
    expect(flow.isActive()).toBe(true);

    // A settles late (aborted or otherwise). Its finally must not release B's
    // active ownership nor clear B's waking/loading state; it emits nothing.
    readiness.pending[0].resolve(READY);
    expect(await promiseA).toEqual({ status: "cancelled" });
    expect(flow.isActive()).toBe(true);
    expect(ui).toEqual({ waking: true, loading: true });
    expect(requestReset).not.toHaveBeenCalled();

    // B continues normally and is the only one that can emit success.
    readiness.pending[1].resolve(READY);
    const resultB = await promiseB;
    expect(resultB).toEqual({ status: "succeeded", data: { ok: true } });
    expect(requestReset).toHaveBeenCalledTimes(1);
    expect(requestReset).toHaveBeenCalledWith("tok-b", "PasswordB1!");
    expect(ui).toEqual({ waking: false, loading: false });
    expect(flow.isActive()).toBe(false);
  });

  it("a superseded attempt cannot emit late error or success callbacks", async () => {
    const resetA = deferred();
    const resetB = deferred();
    const requestReset = vi
      .fn()
      .mockImplementationOnce(() => resetA.promise)
      .mockImplementationOnce(() => resetB.promise);
    const flow = createResetPasswordFlow({
      requestReset,
      waitForReady: vi.fn().mockResolvedValue(READY),
    });

    const onErrorA = vi.fn();
    const onSuccessA = vi.fn();
    const onSuccessB = vi.fn();
    const promiseA = flow.start({
      token: "tok-a",
      newPassword: "PasswordA1!",
      onError: onErrorA,
      onSuccess: onSuccessA,
    });
    await flush();
    expect(requestReset).toHaveBeenCalledTimes(1);

    // Start B while A's POST is in flight (e.g., a rapid second submission).
    const promiseB = flow.start({
      token: "tok-b",
      newPassword: "PasswordB1!",
      onSuccess: onSuccessB,
    });
    await flush();
    expect(requestReset).toHaveBeenCalledTimes(2);

    resetA.resolve({ ok: "a" });
    expect(await promiseA).toEqual({ status: "cancelled" });
    expect(onSuccessA).not.toHaveBeenCalled();

    resetA.resolve(); // no-op, already settled
    resetB.resolve({ ok: "b" });
    expect(await promiseB).toEqual({ status: "succeeded", data: { ok: "b" } });
    expect(onSuccessB).toHaveBeenCalledTimes(1);
    expect(onErrorA).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);
  });

  it("cancel during readiness aborts the wait and sends no reset POST", async () => {
    const readiness = controlledReadiness();
    const requestReset = vi.fn();
    const flow = createResetPasswordFlow({
      requestReset,
      waitForReady: readiness.waitForReady,
    });
    const onWaking = vi.fn();
    const onSuccess = vi.fn();
    const onError = vi.fn();

    const promise = flow.start({
      token: "tok",
      newPassword: "Password1!",
      onWaking,
      onSuccess,
      onError,
    });
    await flush();
    expect(flow.cancel()).toBe(true);
    expect(readiness.pending[0].options.signal.aborted).toBe(true);
    expect(flow.isActive()).toBe(false);

    expect(await promise).toEqual({ status: "cancelled" });
    expect(requestReset).not.toHaveBeenCalled();
    expect(onWaking).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
    expect(flow.cancel()).toBe(false);
  });

  it("does not dispatch the reset POST if closed while readiness is resolving", async () => {
    const readiness = controlledReadiness();
    const requestReset = vi.fn().mockResolvedValue({ ok: true });
    const flow = createResetPasswordFlow({
      requestReset,
      waitForReady: readiness.waitForReady,
    });
    let isOpen = true;
    const promise = flow.start({
      token: "tok",
      newPassword: "Password1!",
      shouldDispatch: () => isOpen,
    });
    await flush();
    isOpen = false;
    readiness.pending[0].resolve(READY);
    expect(await promise).toEqual({ status: "cancelled" });
    expect(requestReset).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);
  });

  it("reports a reset error once, releases ownership, and never replays", async () => {
    const failure = httpError(400, "Invalid or expired reset token");
    const requestReset = vi.fn().mockRejectedValue(failure);
    const flow = createResetPasswordFlow({
      requestReset,
      waitForReady: vi.fn().mockResolvedValue(READY),
    });
    const onError = vi.fn();
    const onSuccess = vi.fn();

    const result = await flow.start({
      token: "bad-token",
      newPassword: "Password1!",
      onError,
      onSuccess,
    });

    expect(result).toEqual({ status: "failed", error: failure });
    expect(requestReset).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledTimes(1);
    expect(onSuccess).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);

    // A new explicit submission is allowed; the failed one was not replayed.
    requestReset.mockResolvedValueOnce({ ok: true });
    const next = await flow.start({
      token: "fresh-token",
      newPassword: "Password2!",
    });
    expect(next).toEqual({ status: "succeeded", data: { ok: true } });
    expect(requestReset).toHaveBeenCalledTimes(2);
  });

  it("reports readiness failure before reset dispatch with no POST", async () => {
    const readinessError = new BackendReadinessError("Server readiness check failed (HTTP 500).", {
      code: "http_error",
      status: 500,
      reason: "http_error",
    });
    const requestReset = vi.fn();
    const flow = createResetPasswordFlow({
      requestReset,
      waitForReady: vi.fn().mockRejectedValue(readinessError),
    });
    const onError = vi.fn();
    const onSuccess = vi.fn();

    const result = await flow.start({
      token: "tok",
      newPassword: "Password1!",
      onError,
      onSuccess,
    });

    expect(result).toEqual({ status: "failed", error: readinessError });
    expect(onError).toHaveBeenCalledWith(readinessError);
    expect(onSuccess).not.toHaveBeenCalled();
    expect(requestReset).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);
  });

  it("success releases ownership and clears via the owning owner callbacks", async () => {
    const flow = createResetPasswordFlow({
      requestReset: vi.fn().mockResolvedValue({ ok: true }),
      waitForReady: vi.fn().mockResolvedValue(READY),
    });
    const onSuccess = vi.fn();
    const onError = vi.fn();

    const result = await flow.start({
      token: "tok",
      newPassword: "Password1!",
      onSuccess,
      onError,
    });

    expect(result.status).toBe("succeeded");
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(onError).not.toHaveBeenCalled();
    expect(flow.isActive()).toBe(false);
  });
});

describe("resetPasswordErrorMessage", () => {
  it("maps HTTP 400 token rejection to actionable fresh-link guidance with the 60-minute TTL", () => {
    expect(PASSWORD_RESET_TTL_MINUTES).toBe(60);
    const message = resetPasswordErrorMessage(httpError(400, "Invalid or expired reset token"));
    expect(message).toContain("invalid, expired, or has already been used");
    expect(message).toContain("60 minutes");
    expect(message).toContain("request a new password-reset link");
    expect(message).not.toBe("Invalid or expired reset token");
  });

  it("preserves backend validation wording for HTTP 422", () => {
    const detail = "Password must be at least 8 characters with a letter and a number";
    expect(resetPasswordErrorMessage(httpError(422, detail))).toBe(detail);
  });

  it("does not map network failures to an expired token", () => {
    const network = new Error("Could not reach the server. Check your connection and try again.");
    expect(resetPasswordErrorMessage(network)).toBe(network.message);
  });

  it("does not map readiness failures to an expired token", () => {
    const readiness = new BackendReadinessError(
      "The server is still starting. Please try again in a moment.",
      { code: "cold_start_timeout", reason: "timeout" }
    );
    expect(resetPasswordErrorMessage(readiness)).toBe(readiness.message);
    expect(resetPasswordErrorMessage(readiness)).not.toContain("reset link");
  });

  it("does not map other HTTP failures to an expired token", () => {
    const server = httpError(500, "Internal Server Error");
    expect(resetPasswordErrorMessage(server)).toBe("Internal Server Error");
    const unauthorized = httpError(401);
    expect(resetPasswordErrorMessage(unauthorized)).toBe("HTTP 401");
  });

  it("falls back to generic copy when the error carries no message", () => {
    expect(resetPasswordErrorMessage(null)).toBe(RESET_PASSWORD_MESSAGES.generic);
    expect(resetPasswordErrorMessage({})).toBe(RESET_PASSWORD_MESSAGES.generic);
  });
});
