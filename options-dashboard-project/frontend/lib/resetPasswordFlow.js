/**
 * Password-reset form flow with cold-start readiness and run ownership.
 *
 * A reset submission waits for backend readiness, then sends exactly ONE
 * POST /auth/account/reset-password. Nothing is retried or replayed.
 *
 * Ownership rules (CodeRabbit finding: reset `finally` could clear a newer
 * submission's waking/loading state):
 *   - Every submission creates its own run + AbortController, and starting a
 *     new submission supersedes (aborts) the previous one.
 *   - Only the run that is still current may emit UI callbacks. A stale run
 *     settling in its `finally` releases nothing and clears no state; only
 *     the owner release path (`finally` in this module) clears the active slot
 *     when it still points at that run.
 *   - Cancel (modal close/unmount) aborts readiness and suppresses callbacks.
 */

import { resetPassword } from "./api";
import { ensureBackendReady, isAbortError } from "./backendReadiness";

export const RESET_PASSWORD_MESSAGES = Object.freeze({
  generic: "Could not update your password. Please try again.",
});

// Mirrors backend/app/config.py PASSWORD_RESET_TTL_MINUTES (default 60).
// Reset tokens are single-use and expire after this TTL.
export const PASSWORD_RESET_TTL_MINUTES = 60;

/**
 * Map a reset-password failure to user-facing copy.
 *
 * The backend returns HTTP 400 with one generic detail ("Invalid or expired
 * reset token") for invalid, expired, already-used, and missing-user tokens;
 * it also returns 400 for those cases only. Validation failures are HTTP 422
 * and network/readiness failures have no HTTP response. Only an HTTP 400
 * response from the reset POST is mapped to fresh-link guidance; every other
 * failure keeps its own message (backend detail or readiness/network copy).
 */
export function resetPasswordErrorMessage(error) {
  const status = error?.response?.status;
  if (status === 400) {
    return `This reset link is invalid, expired, or has already been used. Reset links are valid for ${PASSWORD_RESET_TTL_MINUTES} minutes — request a new password-reset link and try again.`;
  }
  if (error && typeof error.message === "string" && error.message) {
    return error.message;
  }
  return RESET_PASSWORD_MESSAGES.generic;
}

/**
 * Create a reset-password flow controller.
 *
 * @param {Object} [deps]
 * @param {Function} [deps.requestReset] POST /auth/account/reset-password
 * @param {Function} [deps.waitForReady] readiness waiter
 */
export function createResetPasswordFlow(deps = {}) {
  const { requestReset, waitForReady } = deps;

  let activeRun = null;

  function isActive() {
    return Boolean(activeRun);
  }

  function start({
    token,
    newPassword,
    onWaking,
    onSuccess,
    onError,
    shouldDispatch,
  } = {}) {
    // A newer submission supersedes an older one. Abort the old readiness
    // wait; the old run's ownership checks keep it from touching new state.
    const previous = activeRun;
    if (previous) {
      previous.cancelled = true;
      previous.controller.abort();
      if (activeRun === previous) activeRun = null;
    }

    const controller = new AbortController();
    const request = requestReset || resetPassword;
    const wait = waitForReady || ensureBackendReady;
    const run = {
      controller,
      posted: false,
      cancelled: false,
      settled: false,
      promise: null,
    };
    activeRun = run;

    const isCurrent = () => activeRun === run && !run.cancelled && !run.settled;

    const emit = (callback, value) => {
      if (!isCurrent() || typeof callback !== "function") return;
      try {
        callback(value);
      } catch {
        // UI callbacks must never affect the flow.
      }
    };

    run.promise = (async () => {
      try {
        try {
          await wait({
            signal: controller.signal,
            onWaking: () => emit(onWaking),
          });
        } catch (error) {
          if (!isCurrent() || isAbortError(error)) {
            return { status: "cancelled" };
          }
          emit(onError, error);
          return { status: "failed", error };
        }

        if (!isCurrent()) return { status: "cancelled" };

        // Last-moment guard: if the modal closed while readiness was
        // resolving, do not dispatch the reset POST.
        if (typeof shouldDispatch === "function") {
          let allowed = true;
          try {
            allowed = Boolean(shouldDispatch());
          } catch {
            allowed = false;
          }
          if (!allowed) return { status: "cancelled" };
        }

        // The one and only reset POST for this submission.
        run.posted = true;
        let data;
        try {
          data = await request(token, newPassword);
        } catch (error) {
          if (!isCurrent()) return { status: "cancelled" };
          emit(onError, error);
          return { status: "failed", error };
        }

        if (!isCurrent()) return { status: "cancelled" };
        emit(onSuccess, data);
        return { status: "succeeded", data };
      } finally {
        // Release only if this run still owns the active slot. A superseded
        // run reaching `finally` must not clear the newer run's ownership or
        // UI state.
        run.settled = true;
        if (activeRun === run) activeRun = null;
      }
    })();

    run.promise.catch(() => {});
    return run.promise;
  }

  function cancel() {
    const run = activeRun;
    if (!run) return false;
    run.cancelled = true;
    if (activeRun === run) activeRun = null;
    run.controller.abort();
    return true;
  }

  return { start, cancel, isActive };
}
