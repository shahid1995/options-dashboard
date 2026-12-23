/**
 * Email/password login flow with cold-start readiness.
 *
 * Sequence (per user submission):
 *   1. Wait for backend readiness (bounded, shared polling, cancellable).
 *      Closing the modal during this preflight phase cancels the wait and no
 *      login POST is ever sent.
 *   2. Once ready, send exactly ONE credentialed POST /auth/login-email. The
 *      request is never retried or replayed automatically.
 *   3. After the POST is dispatched the backend may set an HttpOnly session
 *      cookie even if the user closes the modal or the component unmounts.
 *      Therefore a dispatched request is kept alive across close/unmount:
 *      success still invokes the handoff callback exactly once, while UI
 *      callbacks (waking/error) are suppressed while the modal is hidden.
 *
 * Concurrency:
 *   - Only one credentialed login attempt may be active at a time. A second
 *     start while an attempt is in flight is rejected with
 *     `code: "already_pending"` and sends no request.
 *   - Each run has its own AbortController and ownership checks, so a stale
 *     (cancelled or settled) attempt can never clear or overwrite newer state
 *     or consume a newer attempt's handoff.
 */

import { loginEmail } from "./api";
import { ensureBackendReady, isAbortError } from "./backendReadiness";

export const EMAIL_LOGIN_MESSAGES = Object.freeze({
  alreadyPending: "Sign-in is already in progress. Please wait.",
  pendingNotice: "Completing sign-in…",
});

export class EmailLoginFlowError extends Error {
  constructor(message, { code } = {}) {
    super(message);
    this.name = "EmailLoginFlowError";
    this.code = code || "email_login_failed";
  }
}

export function isEmailLoginPendingError(error) {
  return Boolean(error) && error.code === "already_pending";
}

/**
 * Create an email login flow controller.
 *
 * @param {Object} [deps]
 * @param {Function} [deps.requestLogin] credentialed login POST (email, password)
 * @param {Function} [deps.waitForReady] readiness waiter (ensureBackendReady)
 */
export function createEmailLoginFlow(deps = {}) {
  const { requestLogin, waitForReady } = deps;

  let activeRun = null;

  function isActive() {
    return Boolean(activeRun);
  }

  function isPosted() {
    return Boolean(activeRun && activeRun.posted);
  }

  /**
   * Start a login attempt.
   *
   * Returns a promise resolving to one of:
   *   { status: "succeeded", data }
   *   { status: "failed", error }
   *   { status: "cancelled" }
   * Rejects only when another attempt is already active
   * (EmailLoginFlowError with code "already_pending").
   */
  function start({
    email,
    password,
    onWaking,
    onPosted,
    onSuccess,
    onError,
    shouldDispatch,
  } = {}) {
    if (activeRun) {
      return Promise.reject(
        new EmailLoginFlowError(EMAIL_LOGIN_MESSAGES.alreadyPending, {
          code: "already_pending",
        })
      );
    }

    const controller = new AbortController();
    const request = requestLogin || loginEmail;
    const wait = waitForReady || ensureBackendReady;
    const run = {
      controller,
      posted: false,
      cancelled: false,
      uiClosed: false,
      settled: false,
      successDelivered: false,
      promise: null,
    };
    activeRun = run;

    const isCurrent = () => activeRun === run && !run.cancelled && !run.settled;

    // UI callbacks are suppressed while the modal is hidden or the component
    // that started the attempt is gone.
    const emitUI = (callback, value) => {
      if (!isCurrent() || run.uiClosed || typeof callback !== "function") return;
      try {
        callback(value);
      } catch {
        // UI callbacks must never affect the flow.
      }
    };

    // The success handoff is not UI decoration: once the credentialed POST
    // has been dispatched, the browser may already hold a server session, so
    // a successful response must hand off even if the modal is hidden.
    const emitHandoff = (callback, value) => {
      if (!isCurrent() || typeof callback !== "function") return;
      try {
        callback(value);
      } catch {
        // Handoff callback failures must not break flow cleanup.
      }
    };

    run.promise = (async () => {
      try {
        try {
          await wait({
            signal: controller.signal,
            onWaking: () => emitUI(onWaking),
          });
        } catch (error) {
          // Readiness failure or abort before the login POST: no POST was
          // sent, so this attempt simply ends.
          if (!isCurrent() || isAbortError(error)) {
            return { status: "cancelled" };
          }
          emitUI(onError, error);
          return { status: "failed", error };
        }

        if (!isCurrent()) return { status: "cancelled" };

        // Last-moment guard: if the modal was closed while readiness was
        // resolving, do not dispatch the credentialed POST.
        if (typeof shouldDispatch === "function") {
          let allowed = true;
          try {
            allowed = Boolean(shouldDispatch());
          } catch {
            allowed = false;
          }
          if (!allowed) return { status: "cancelled" };
        }

        // Point of no return: the single credentialed login POST. Flagged
        // before dispatch so no code path can issue a second one.
        run.posted = true;
        emitUI(onPosted);

        let data;
        try {
          data = await request(email, password);
        } catch (error) {
          if (!isCurrent()) return { status: "cancelled" };
          emitUI(onError, error);
          return { status: "failed", error };
        }

        if (!isCurrent()) return { status: "cancelled" };
        if (!run.successDelivered) {
          run.successDelivered = true;
          emitHandoff(onSuccess, data);
        }
        return { status: "succeeded", data };
      } finally {
        run.settled = true;
        if (activeRun === run) activeRun = null;
      }
    })();

    // Callers may not await the returned promise; prevent unhandled-rejection
    // noise for the already-handled internal paths.
    run.promise.catch(() => {});
    return run.promise;
  }

  /**
   * Modal closed or component unmounted. Suppresses UI callbacks. A
   * still-preflight attempt is cancelled (readiness wait aborted, no POST);
   * a dispatched POST is kept alive so its success still hands off.
   */
  function close() {
    const run = activeRun;
    if (!run) return { cancelled: false, keptAlive: false };
    run.uiClosed = true;
    if (!run.posted) {
      run.cancelled = true;
      if (activeRun === run) activeRun = null;
      run.controller.abort();
      return { cancelled: true, keptAlive: false };
    }
    return { cancelled: false, keptAlive: true };
  }

  /** Modal reopened: allow UI callbacks for an already-dispatched login. */
  function open() {
    const run = activeRun;
    if (!run) return;
    run.uiClosed = false;
  }

  return { start, close, open, isActive, isPosted };
}
