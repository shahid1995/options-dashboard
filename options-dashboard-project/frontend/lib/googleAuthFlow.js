/**
 * Google Sign-In redirect flow with cold-start readiness.
 *
 * Sequence (per user click):
 *   1. Guard: missing client id fails fast with a config message and makes
 *      no network requests.
 *   2. Wait for backend readiness (bounded, shared polling, cancellable).
 *      If the backend is not ready yet the UI is told to show
 *      "Waking the staging server…".
 *   3. Once ready, request HMAC-signed OAuth state/nonce with a SINGLE
 *      POST /auth/google/state. This request is never retried or replayed:
 *      if it fails, the user must click again (manual retry).
 *   4. Redirect to Google with the returned state/nonce.
 *
 * Concurrent clicks share one in-flight attempt. Cancelling (unmount/close)
 * aborts the readiness wait and suppresses navigation and UI callbacks;
 * nothing is replayed.
 */

import { getGoogleState } from "./api";
import {
  ensureBackendReady,
  isAbortError,
  READINESS_MESSAGES,
  BackendReadinessError,
} from "./backendReadiness";

export const GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth";

export const GOOGLE_AUTH_MESSAGES = Object.freeze({
  notConfigured: "Google Sign-In not configured.",
  waking: READINESS_MESSAGES.waking,
  cancelled: "Sign-in was cancelled.",
  initializeFailed: "Failed to initialize Google Sign-In. Please try again.",
  networkFailed: "Could not reach the server. Check your connection and try again.",
});

export class GoogleAuthFlowError extends Error {
  constructor(message, { code, status = null, cause } = {}) {
    super(message);
    this.name = "GoogleAuthFlowError";
    this.code = code || "google_auth_failed";
    this.status = status;
    if (cause !== undefined) this.cause = cause;
  }
}

export function isAuthFlowCancelled(error) {
  return Boolean(error) && (error.code === "cancelled" || isAbortError(error));
}

/**
 * Build the Google OAuth redirect URL. Preserves the existing contract:
 * response_type=id_token, the backend's state and nonce, and the caller's
 * origin as redirect_uri. No credentials are placed in storage.
 */
export function buildGoogleAuthUrl({ clientId, state, nonce, redirectUri }) {
  const params = new URLSearchParams({
    client_id: clientId,
    redirect_uri: redirectUri,
    response_type: "id_token",
    scope: "openid email profile",
    nonce,
    state,
    prompt: "select_account",
  });
  return `${GOOGLE_AUTH_ENDPOINT}?${params.toString()}`;
}

function cancelledError() {
  return new GoogleAuthFlowError(GOOGLE_AUTH_MESSAGES.cancelled, { code: "cancelled" });
}

function mapStateRequestError(error) {
  if (error instanceof GoogleAuthFlowError) return error;
  // Genuine HTTP error from the backend (4xx/5xx): surface a distinct message,
  // never the "could not reach the server" copy.
  if (error?.response) {
    const status = error.response.status;
    const detail = error.response.data?.detail;
    const message =
      typeof detail === "string" && detail
        ? detail
        : `Could not start Google Sign-In (HTTP ${status}). Please try again.`;
    return new GoogleAuthFlowError(message, { code: "state_request_http_error", status, cause: error });
  }
  // No response at all (connection dropped/timeout/CORS). Not retried: auth
  // POSTs are never replayed automatically.
  return new GoogleAuthFlowError(GOOGLE_AUTH_MESSAGES.networkFailed, {
    code: "state_request_network_error",
    cause: error,
  });
}

/**
 * Create a Google auth flow controller.
 *
 * @param {Object} [deps]
 * @param {string} [deps.clientId] NEXT_PUBLIC_GOOGLE_CLIENT_ID
 * @param {Function} [deps.requestState] POST /auth/google/state (no args)
 * @param {Function} [deps.waitForReady] readiness waiter
 * @param {Function} [deps.navigate] receives the Google URL
 * @param {Function} [deps.getOrigin] returns the OAuth redirect origin
 */
export function createGoogleAuthFlow(deps = {}) {
  const {
    clientId = process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID || "",
    requestState = getGoogleState,
    waitForReady = ensureBackendReady,
    navigate = (url) => {
      window.location.assign(url);
    },
    getOrigin = () => window.location.origin,
  } = deps;

  let activeRun = null;
  let disposed = false;

  function start({ onWaking, onPhase } = {}) {
    if (disposed) {
      return Promise.reject(cancelledError());
    }
    if (!clientId) {
      return Promise.reject(
        new GoogleAuthFlowError(GOOGLE_AUTH_MESSAGES.notConfigured, { code: "not_configured" })
      );
    }
    // Dedupe concurrent clicks: the second caller joins the first attempt and
    // triggers no extra readiness probe or state POST.
    if (activeRun) {
      return activeRun.promise;
    }

    const controller = new AbortController();
    const run = { controller, cancelled: false, stateRequested: false, promise: null };
    activeRun = run;

    const isCurrent = () =>
      activeRun === run && !run.cancelled && !controller.signal.aborted && !disposed;

    const emit = (callback, value) => {
      if (!isCurrent() || typeof callback !== "function") return;
      try {
        callback(value);
      } catch {
        // UI callbacks must not affect the flow.
      }
    };

    run.promise = (async () => {
      try {
        emit(onPhase, "checking");

        try {
          await waitForReady({
            signal: controller.signal,
            onWaking: () => {
              emit(onPhase, "waking");
              emit(onWaking);
            },
          });
        } catch (error) {
          if (!isCurrent() || isAbortError(error)) throw cancelledError();
          if (error instanceof BackendReadinessError) throw error;
          throw error;
        }

        if (!isCurrent()) throw cancelledError();

        emit(onPhase, "initializing");

        // The one and only state POST for this attempt. Flagged before the
        // call so no code path can issue a second one.
        if (run.stateRequested) throw cancelledError();
        run.stateRequested = true;

        let payload;
        try {
          payload = await requestState();
        } catch (error) {
          if (!isCurrent()) throw cancelledError();
          throw mapStateRequestError(error);
        }

        if (!isCurrent()) throw cancelledError();

        const state = payload?.state;
        const nonce = payload?.nonce;
        const origin = getOrigin();
        if (
          typeof state !== "string" ||
          !state ||
          typeof nonce !== "string" ||
          !nonce ||
          typeof origin !== "string" ||
          !origin
        ) {
          throw new GoogleAuthFlowError(GOOGLE_AUTH_MESSAGES.initializeFailed, {
            code: "invalid_state_response",
          });
        }

        const url = buildGoogleAuthUrl({ clientId, state, nonce, redirectUri: origin });
        emit(onPhase, "redirecting");
        navigate(url);
        return { status: "redirecting", url };
      } finally {
        if (activeRun === run) activeRun = null;
      }
    })();

    // Avoid unhandled-rejection noise when the UI triggers start() and handles
    // errors via its own catch; callers still receive the rejection.
    run.promise.catch(() => {});
    return run.promise;
  }

  /** Cancel the in-flight attempt (unmount/close). Safe to call repeatedly. */
  function cancel() {
    const run = activeRun;
    if (!run) return;
    run.cancelled = true;
    if (activeRun === run) activeRun = null;
    run.controller.abort();
  }

  /** Cancel and permanently disable this controller. */
  function dispose() {
    disposed = true;
    cancel();
  }

  return {
    start,
    cancel,
    dispose,
    isActive: () => Boolean(activeRun),
  };
}
