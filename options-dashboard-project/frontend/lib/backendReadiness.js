/**
 * Backend readiness for cold-starting staging deployments.
 *
 * Render staging sleeps when idle and needs tens of seconds to boot. During
 * that window the edge answers 502/503/504 (or the connection is dropped /
 * times out). This module waits for the backend's *readiness* endpoint
 * (GET /readiness — database + token store), not its liveness endpoint
 * (/health would report the process alive before it can serve requests).
 *
 * Safety properties:
 *  - Only GET /readiness is issued here — no business records are read or
 *    written, no cookies/session are sent (withCredentials: false), and the
 *    response is never served from cache (a unique `_ts` query param makes
 *    every probe a distinct URL). No custom request headers are added: the
 *    backend CORS allow-list only covers Content-Type and X-Session-Id, so a
 *    Cache-Control/Pragma request header would trip a preflight and make the
 *    probe fail before it reaches the API. Staying header-free keeps this a
 *    CORS "simple" GET.
 *  - Only transient failures are retried: no response, timeout, and HTTP
 *    502/503/504. Any other HTTP status (400/401/403/404/500/…) is surfaced
 *    as a distinct, non-retryable error — genuine HTTP errors are never
 *    masked as network failures.
 *  - The whole wait is bounded (~90 s by default) and every request has its
 *    own timeout, so a sleeping backend can never leave the UI pending
 *    forever.
 *  - Concurrent callers share a single polling loop (single-flight), so
 *    clicking twice never doubles the traffic. Each caller may cancel its own
 *    wait with an AbortSignal; the shared loop stops once nobody is waiting.
 */

import { api } from "./api";

export const READINESS_PATH = "/readiness";

export const READINESS_POLICY = Object.freeze({
  totalBudgetMs: 90000,
  attemptTimeoutMs: 10000,
  initialDelayMs: 1000,
  maxDelayMs: 8000,
  backoffFactor: 2,
});

/** HTTP statuses that mean "the platform is still starting"; safe to retry. */
export const RETRYABLE_READINESS_STATUSES = Object.freeze([502, 503, 504]);

export const READINESS_MESSAGES = Object.freeze({
  waking: "Waking the staging server…",
  timeout: "The server is still starting. Please try again in a moment.",
  aborted: "Sign-in was cancelled.",
});

export class BackendReadinessError extends Error {
  constructor(message, { code, status = null, retryable = false, reason = null } = {}) {
    super(message);
    this.name = "BackendReadinessError";
    this.code = code || "readiness_failed";
    this.status = status;
    this.retryable = retryable;
    this.reason = reason;
  }
}

export function isAbortError(error) {
  return Boolean(error) && (error.code === "aborted" || error.name === "AbortError");
}

export function isColdStartTimeoutError(error) {
  return Boolean(error) && error.code === "cold_start_timeout";
}

function abortError() {
  const error = new BackendReadinessError(READINESS_MESSAGES.aborted, {
    code: "aborted",
    reason: "aborted",
  });
  error.name = "AbortError";
  return error;
}

function coldStartTimeoutError() {
  return new BackendReadinessError(READINESS_MESSAGES.timeout, {
    code: "cold_start_timeout",
    retryable: false,
    reason: "timeout",
  });
}

function statusFromThrownError(error) {
  const status = error?.response?.status;
  if (Number.isInteger(status) && status > 0) return status;
  const direct = error?.status;
  if (Number.isInteger(direct) && direct > 0) return direct;
  return null;
}

function classifyReadinessResponse(status, data) {
  if (status === 200) {
    return { ready: true, retryable: false, status };
  }
  if (RETRYABLE_READINESS_STATUSES.includes(status)) {
    return { ready: false, retryable: true, status, reason: "unavailable" };
  }
  const detail = typeof data?.detail === "string" && data.detail ? data.detail : null;
  return {
    ready: false,
    retryable: false,
    status,
    reason: "http_error",
    message: detail || `Server readiness check failed (HTTP ${status}).`,
  };
}

/**
 * Perform a single uncached readiness probe. Never throws for network/HTTP
 * failures — it returns a classification so the caller can decide whether the
 * failure is transient.
 *
 * Returns one of:
 *   { ready: true, status: 200 }
 *   { ready: false, retryable: true, reason: "unavailable" | "network" | "timeout", status? }
 *   { ready: false, retryable: false, reason: "http_error", status, message }
 *   { ready: false, retryable: false, aborted: true }
 */
export async function probeBackendReadiness({
  signal,
  timeoutMs = READINESS_POLICY.attemptTimeoutMs,
  client = api,
  now = () => Date.now(),
} = {}) {
  if (signal?.aborted) {
    return { ready: false, retryable: false, aborted: true };
  }

  const effectiveTimeoutMs = Math.max(1, Number(timeoutMs) || READINESS_POLICY.attemptTimeoutMs);
  const controller = new AbortController();
  let timedOut = false;
  const onCallerAbort = () => controller.abort();
  if (signal) signal.addEventListener("abort", onCallerAbort, { once: true });
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, effectiveTimeoutMs);

  try {
    const response = await client.get(READINESS_PATH, {
      // Cache-busting timestamp so neither the browser nor an intermediary
      // serves a stale "ready" or "unavailable" answer. Deliberately no
      // custom request headers: Cache-Control/Pragma are not CORS-safelisted
      // and are not in the backend's allow_headers, so they would make the
      // preflight fail before the probe reached the API.
      params: { _ts: now() },
      // Per-request ceiling; the coordinator also caps each attempt against
      // the remaining total budget.
      timeout: effectiveTimeoutMs,
      signal: controller.signal,
      // Read the status ourselves so 502/503/504 are classified here rather
      // than becoming axios "no response" errors.
      validateStatus: () => true,
      // Readiness needs no session; keep cookies out of the probe.
      withCredentials: false,
    });

    if (signal?.aborted) {
      return { ready: false, retryable: false, aborted: true };
    }
    const status = response?.status;
    if (typeof status !== "number") {
      return { ready: false, retryable: true, reason: "network" };
    }
    return classifyReadinessResponse(status, response.data);
  } catch (error) {
    if (signal?.aborted) {
      return { ready: false, retryable: false, aborted: true };
    }
    // If a client/adapter/interceptor rejected with an HTTP status anyway,
    // classify it by status — never flatten a genuine HTTP error into a
    // retryable "network" failure.
    const status = statusFromThrownError(error);
    if (status !== null) {
      const classified = classifyReadinessResponse(
        status,
        error?.response?.data ?? error?.data
      );
      if (classified.ready) {
        // A rejected request is never a readiness success, even if it carries
        // a 200 status through some custom adapter/interceptor.
        return {
          ready: false,
          retryable: false,
          status,
          reason: "http_error",
          message: `Server readiness check failed (HTTP ${status}).`,
        };
      }
      return classified;
    }
    if (timedOut) {
      return { ready: false, retryable: true, reason: "timeout" };
    }
    // No response at all (connection refused/reset, DNS, CORS/TLS failure).
    return { ready: false, retryable: true, reason: "network" };
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener("abort", onCallerAbort);
  }
}

/** Sleep that rejects immediately (and clears its timer) on abort. */
function abortableSleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(abortError());
      return;
    }
    const waitMs = Math.max(0, Number(ms) || 0);
    const onAbort = () => {
      clearTimeout(timer);
      cleanup();
      reject(abortError());
    };
    const cleanup = () => {
      if (signal) signal.removeEventListener("abort", onAbort);
    };
    const timer = setTimeout(() => {
      cleanup();
      resolve();
    }, waitMs);
    if (signal) signal.addEventListener("abort", onAbort, { once: true });
  });
}

/**
 * Create an isolated readiness coordinator. Production uses the module-level
 * singleton (`ensureBackendReady`); tests inject a deterministic `probe` and
 * fake timers.
 */
export function createReadinessCoordinator({
  probe = probeBackendReadiness,
  sleep = abortableSleep,
  now = () => Date.now(),
  policy = READINESS_POLICY,
} = {}) {
  const effectivePolicy = { ...READINESS_POLICY, ...(policy || {}) };
  let inflight = null;

  function finish(entry) {
    entry.settled = true;
    if (inflight === entry) inflight = null;
  }

  function notifyWaking(entry) {
    for (const waiter of Array.from(entry.waiters)) {
      if (waiter.aborted || waiter.woken) continue;
      waiter.woken = true;
      if (typeof waiter.onWaking === "function") {
        try {
          waiter.onWaking();
        } catch {
          // A UI callback must never break the polling loop or other waiters.
        }
      }
    }
  }

  function detachWaiter(entry, waiter) {
    entry.waiters.delete(waiter);
    if (entry.waiters.size === 0 && !entry.settled) {
      // Everyone cancelled: stop polling and release timers/network at once.
      if (inflight === entry) inflight = null;
      entry.controller.abort();
    }
  }

  async function runLoop(entry, internalSignal) {
    const deadline = now() + effectivePolicy.totalBudgetMs;
    let delayMs = effectivePolicy.initialDelayMs;

    for (;;) {
      if (internalSignal.aborted) throw abortError();
      const remaining = deadline - now();
      if (remaining <= 0) throw coldStartTimeoutError();

      const attemptTimeoutMs = Math.max(
        1,
        Math.min(effectivePolicy.attemptTimeoutMs, remaining)
      );

      let result;
      try {
        result = await probe({ signal: internalSignal, timeoutMs: attemptTimeoutMs });
      } catch (error) {
        if (internalSignal.aborted || isAbortError(error)) throw abortError();
        const status = statusFromThrownError(error);
        if (status !== null) {
          // A thrown error that carries an HTTP status is still an HTTP
          // answer: apply the same 502/503/504-vs-everything-else rule.
          const classified = classifyReadinessResponse(
            status,
            error?.response?.data ?? error?.data
          );
          if (classified.retryable) {
            result = classified;
          } else {
            throw new BackendReadinessError(
              classified.message || "Server readiness check failed.",
              {
                code: "http_error",
                status,
                retryable: false,
                reason: "http_error",
              }
            );
          }
        } else {
          // An unexpected probe failure with no response is treated as a
          // transient connection problem, never as a confirmed HTTP answer.
          result = { ready: false, retryable: true, reason: "network" };
        }
      }

      if (internalSignal.aborted || result?.aborted) throw abortError();
      if (result?.ready) return { ready: true };

      if (!result?.retryable) {
        throw new BackendReadinessError(
          result?.message || "Server readiness check failed.",
          {
            code: result?.status ? "http_error" : "readiness_failed",
            status: result?.status ?? null,
            retryable: false,
            reason: result?.reason || "http_error",
          }
        );
      }

      // Not ready yet (still booting or unreachable): tell the UI once.
      entry.waking = true;
      notifyWaking(entry);

      const remainingAfterAttempt = deadline - now();
      if (remainingAfterAttempt <= 0) throw coldStartTimeoutError();
      await sleep(Math.min(delayMs, remainingAfterAttempt), internalSignal);
      delayMs = Math.min(delayMs * effectivePolicy.backoffFactor, effectivePolicy.maxDelayMs);

      if (internalSignal.aborted) throw abortError();
      if (now() >= deadline) throw coldStartTimeoutError();
    }
  }

  /**
   * Wait until the backend is ready. Concurrent calls join one shared polling
   * loop; each caller can cancel independently via its own AbortSignal.
   *
   * @param {Object} [options]
   * @param {AbortSignal} [options.signal]
   * @param {Function} [options.onWaking] called at most once if the backend
   *   is not ready on the first probe and the wait is still running.
   * @returns {Promise<{ready: true}>}
   */
  function wait({ signal, onWaking } = {}) {
    if (signal?.aborted) {
      return Promise.reject(abortError());
    }

    let entry = inflight;
    if (!entry) {
      const controller = new AbortController();
      entry = { controller, waiters: new Set(), settled: false, waking: false, promise: null };
      inflight = entry;
      const created = entry;
      created.promise = runLoop(created, controller.signal).then(
        (value) => {
          finish(created);
          return value;
        },
        (error) => {
          finish(created);
          throw error;
        }
      );
      // Cancelling the last waiter rejects the loop on purpose; swallow that
      // rejection here so it never surfaces as an unhandled promise rejection.
      created.promise.catch(() => {});
    }

    const waiter = { onWaking, woken: false, aborted: false };
    entry.waiters.add(waiter);

    return new Promise((resolve, reject) => {
      let settled = false;

      const cleanup = () => {
        if (signal) signal.removeEventListener("abort", onAbort);
      };

      const onAbort = () => {
        if (settled) return;
        settled = true;
        cleanup();
        waiter.aborted = true;
        detachWaiter(entry, waiter);
        reject(abortError());
      };

      if (signal) signal.addEventListener("abort", onAbort, { once: true });

      // A caller joining a wait that has already entered the waking phase
      // should see the same status immediately.
      if (entry.waking && typeof onWaking === "function") {
        waiter.woken = true;
        try {
          onWaking();
        } catch {
          // ignore callback failures
        }
      }

      entry.promise.then(
        (value) => {
          if (settled) return;
          settled = true;
          cleanup();
          entry.waiters.delete(waiter);
          resolve(value);
        },
        (error) => {
          if (settled) return;
          settled = true;
          cleanup();
          entry.waiters.delete(waiter);
          reject(error);
        }
      );
    });
  }

  return { wait };
}

const defaultCoordinator = createReadinessCoordinator();

/**
 * Shared production entry point: resolves when GET /readiness answers 200,
 * rejects with a BackendReadinessError otherwise (cold_start_timeout,
 * http_error, aborted). A later call after settlement starts a fresh wait, so
 * manual retry is always possible.
 */
export function ensureBackendReady(options = {}) {
  return defaultCoordinator.wait(options);
}
