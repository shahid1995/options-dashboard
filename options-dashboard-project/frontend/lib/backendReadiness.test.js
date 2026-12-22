import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { api } from "./api";
import {
  READINESS_POLICY,
  READINESS_MESSAGES,
  RETRYABLE_READINESS_STATUSES,
  BackendReadinessError,
  probeBackendReadiness,
  createReadinessCoordinator,
  ensureBackendReady,
  isAbortError,
  isColdStartTimeoutError,
} from "./backendReadiness";

const ok = { ready: true, retryable: false, status: 200 };
const unavailable = (status = 503) => ({
  ready: false,
  retryable: true,
  status,
  reason: "unavailable",
});

/** Capture the settlement of a promise without triggering unhandled rejections. */
const settle = (promise) =>
  promise.then(
    (value) => ({ ok: true, value }),
    (error) => ({ ok: false, error })
  );

describe("readiness policy constants", () => {
  it("bounds the wait to ~90s, caps each probe, and retries only 502/503/504", () => {
    expect(READINESS_POLICY.totalBudgetMs).toBe(90000);
    expect(READINESS_POLICY.attemptTimeoutMs).toBeLessThan(READINESS_POLICY.totalBudgetMs);
    expect(RETRYABLE_READINESS_STATUSES).toEqual([502, 503, 504]);
    expect(READINESS_MESSAGES.waking).toBe("Waking the staging server…");
  });
});

describe("probeBackendReadiness — single GET /readiness classification", () => {
  let client;

  beforeEach(() => {
    client = { get: vi.fn() };
  });

  it("treats 200 as ready", async () => {
    client.get.mockResolvedValue({ status: 200, data: { status: "ready" } });
    await expect(probeBackendReadiness({ client })).resolves.toMatchObject({
      ready: true,
      status: 200,
    });
  });

  it("sends a cache-busted, cookie-free GET /readiness with timeout, signal and validateStatus", async () => {
    client.get.mockResolvedValue({ status: 200, data: { status: "ready" } });
    const controller = new AbortController();

    await probeBackendReadiness({
      client,
      signal: controller.signal,
      timeoutMs: 5000,
      now: () => 1234567890,
    });

    expect(client.get).toHaveBeenCalledTimes(1);
    const [url, config] = client.get.mock.calls[0];
    expect(url).toBe("/readiness");
    expect(config.params).toEqual({ _ts: 1234567890 });
    expect(config.timeout).toBe(5000);
    expect(config.signal).toBeInstanceOf(AbortSignal);
    expect(config.validateStatus(503)).toBe(true);
    expect(config.validateStatus(200)).toBe(true);
    expect(config.withCredentials).toBe(false);
  });

  it("adds no headers the backend CORS allow-list rejects (no Cache-Control/Pragma preflight failure)", async () => {
    // The backend CORS allow_headers is only Content-Type and X-Session-Id.
    // Any Cache-Control/Pragma request header would fail the preflight and
    // make every probe look like a network failure in the real browser.
    client.get.mockResolvedValue({ status: 200, data: { status: "ready" } });

    await probeBackendReadiness({ client });

    const [, config] = client.get.mock.calls[0];
    const headerNames = Object.keys(config.headers || {}).map((name) => name.toLowerCase());
    expect(headerNames).not.toContain("cache-control");
    expect(headerNames).not.toContain("pragma");
    expect(headerNames).toEqual([]);
  });

  it("uses a fresh cache-busting timestamp on every probe", async () => {
    client.get.mockResolvedValue({ status: 200, data: { status: "ready" } });
    let clock = 1000;
    const now = () => (clock += 1);

    await probeBackendReadiness({ client, now });
    await probeBackendReadiness({ client, now });

    expect(client.get.mock.calls[0][1].params._ts).toBe(1001);
    expect(client.get.mock.calls[1][1].params._ts).toBe(1002);
  });

  it.each([502, 503, 504])("classifies HTTP %i as retryable unavailable", async (status) => {
    client.get.mockResolvedValue({ status, data: { status: "degraded" } });
    await expect(probeBackendReadiness({ client })).resolves.toMatchObject({
      ready: false,
      retryable: true,
      status,
      reason: "unavailable",
    });
  });

  it.each([400, 401, 403, 404, 500])(
    "keeps HTTP %i as a non-retryable HTTP error (not a cold start, not a network error)",
    async (status) => {
      client.get.mockResolvedValue({
        status,
        data: { detail: `backend says ${status}` },
      });
      await expect(probeBackendReadiness({ client })).resolves.toEqual({
        ready: false,
        retryable: false,
        status,
        reason: "http_error",
        message: `backend says ${status}`,
      });
    }
  );

  it("uses a status-specific message when a non-retryable response has no detail", async () => {
    client.get.mockResolvedValue({ status: 401, data: {} });
    const result = await probeBackendReadiness({ client });
    expect(result).toMatchObject({ retryable: false, status: 401 });
    expect(result.message).toContain("HTTP 401");
    expect(result.message).not.toMatch(/reach the server/i);
  });

  it("classifies a connection failure (no response) as retryable network", async () => {
    client.get.mockRejectedValue(new Error("Network Error"));
    await expect(probeBackendReadiness({ client })).resolves.toMatchObject({
      ready: false,
      retryable: true,
      reason: "network",
    });
  });

  it("classifies a rejected error that carries an HTTP status by that status", async () => {
    client.get.mockRejectedValue({
      response: { status: 401, data: { detail: "readiness requires auth" } },
    });
    await expect(probeBackendReadiness({ client })).resolves.toEqual({
      ready: false,
      retryable: false,
      status: 401,
      reason: "http_error",
      message: "readiness requires auth",
    });

    client.get.mockRejectedValue({ response: { status: 503, data: {} } });
    await expect(probeBackendReadiness({ client })).resolves.toMatchObject({
      ready: false,
      retryable: true,
      status: 503,
      reason: "unavailable",
    });
  });

  it("never treats a rejected request carrying status 200 as ready", async () => {
    client.get.mockRejectedValue({ response: { status: 200, data: { status: "ready" } } });
    await expect(probeBackendReadiness({ client })).resolves.toEqual({
      ready: false,
      retryable: false,
      status: 200,
      reason: "http_error",
      message: "Server readiness check failed (HTTP 200).",
    });
  });

  it("ignores non-integer or non-positive thrown status values and falls back to network", async () => {
    client.get.mockRejectedValue({ status: NaN, data: {} });
    await expect(probeBackendReadiness({ client })).resolves.toMatchObject({
      ready: false,
      retryable: true,
      reason: "network",
    });

    client.get.mockRejectedValue({ status: 0 });
    await expect(probeBackendReadiness({ client })).resolves.toMatchObject({
      ready: false,
      retryable: true,
      reason: "network",
    });
  });

  it("classifies a per-request timeout as retryable timeout", async () => {
    vi.useFakeTimers();
    client.get.mockImplementation(
      (url, config) =>
        new Promise((_, reject) => {
          config.signal.addEventListener("abort", () => reject(new Error("canceled")));
        })
    );

    const probePromise = probeBackendReadiness({ client, timeoutMs: 2500 });
    await vi.advanceTimersByTimeAsync(2500);
    await expect(probePromise).resolves.toMatchObject({
      ready: false,
      retryable: true,
      reason: "timeout",
    });
    expect(vi.getTimerCount()).toBe(0);
    vi.useRealTimers();
  });

  it("reports caller cancellation as aborted (not retryable)", async () => {
    const controller = new AbortController();
    client.get.mockImplementation(
      (url, config) =>
        new Promise((_, reject) => {
          config.signal.addEventListener("abort", () => reject(new Error("canceled")));
        })
    );

    const probePromise = probeBackendReadiness({ client, signal: controller.signal });
    controller.abort();
    await expect(probePromise).resolves.toMatchObject({
      ready: false,
      retryable: false,
      aborted: true,
    });
  });

  it("does not call the API when already aborted", async () => {
    const controller = new AbortController();
    controller.abort();
    await expect(
      probeBackendReadiness({ client, signal: controller.signal })
    ).resolves.toMatchObject({ aborted: true });
    expect(client.get).not.toHaveBeenCalled();
  });
});

describe("probeBackendReadiness — default axios client", () => {
  it("issues GET /readiness through the shared api client", async () => {
    const originalAdapter = api.defaults.adapter;
    const seen = [];
    api.defaults.adapter = async (config) => {
      seen.push(config);
      if (seen.length === 1) {
        return {
          data: { status: "degraded" },
          status: 503,
          statusText: "Service Unavailable",
          headers: {},
          config,
        };
      }
      return {
        data: { status: "ready" },
        status: 200,
        statusText: "OK",
        headers: {},
        config,
      };
    };

    try {
      await expect(probeBackendReadiness({ timeoutMs: 2000 })).resolves.toMatchObject({
        ready: false,
        retryable: true,
        status: 503,
      });
      await expect(probeBackendReadiness({ timeoutMs: 2000 })).resolves.toMatchObject({
        ready: true,
        status: 200,
      });

      expect(seen).toHaveLength(2);
      expect(seen[0].url).toBe("/readiness");
      expect(String(seen[0].method).toLowerCase()).toBe("get");
      expect(seen[0].params._ts).toEqual(expect.any(Number));
      expect(seen[0].withCredentials).toBe(false);
      const sentHeaders = {};
      for (const [name, value] of Object.entries(seen[0].headers || {})) {
        sentHeaders[name.toLowerCase()] = value;
      }
      expect(sentHeaders["cache-control"]).toBeUndefined();
      expect(sentHeaders.pragma).toBeUndefined();
      // Only axios' own defaults (Accept and Content-Type, both covered by
      // the backend CORS allow-list) may be present — never Cache-Control or
      // Pragma, which the backend does not allow.
      expect(
        Object.keys(sentHeaders).filter(
          (name) => name !== "accept" && name !== "content-type"
        )
      ).toEqual([]);
    } finally {
      api.defaults.adapter = originalAdapter;
    }
  });
});

describe("createReadinessCoordinator — bounded retry", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-22T00:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("resolves immediately when the backend is ready (no waking state, one probe)", async () => {
    const probe = vi.fn().mockResolvedValue(ok);
    const onWaking = vi.fn();
    const coordinator = createReadinessCoordinator({ probe });

    await expect(coordinator.wait({ onWaking })).resolves.toEqual({ ready: true });
    expect(probe).toHaveBeenCalledTimes(1);
    expect(onWaking).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("waits through 502/503/504 with increasing delays and resolves once ready", async () => {
    const answers = [
      unavailable(502),
      unavailable(503),
      unavailable(504),
      ok,
    ];
    const probeTimes = [];
    const probe = vi.fn(async () => {
      probeTimes.push(Date.now());
      return answers.shift();
    });
    const onWaking = vi.fn();
    const coordinator = createReadinessCoordinator({ probe });

    const outcome = settle(coordinator.wait({ onWaking }));
    await vi.advanceTimersByTimeAsync(0);
    expect(probe).toHaveBeenCalledTimes(1);
    expect(onWaking).toHaveBeenCalledTimes(1);

    // 1s, then 2s, then 4s between probes; never faster than the backoff.
    await vi.advanceTimersByTimeAsync(1000);
    await vi.advanceTimersByTimeAsync(2000);
    await vi.advanceTimersByTimeAsync(4000);

    await expect(outcome).resolves.toEqual({ ok: true, value: { ready: true } });
    expect(probe).toHaveBeenCalledTimes(4);
    expect(probeTimes.map((t) => t - probeTimes[0])).toEqual([0, 1000, 3000, 7000]);
    expect(onWaking).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("gives up with a cold-start timeout at the total budget when never ready", async () => {
    const probe = vi.fn(async () => unavailable(503));
    const onWaking = vi.fn();
    const coordinator = createReadinessCoordinator({ probe });
    const startedAt = Date.now();

    const outcome = settle(coordinator.wait({ onWaking }));
    await vi.advanceTimersByTimeAsync(READINESS_POLICY.totalBudgetMs + 1000);
    const result = await outcome;

    expect(result.ok).toBe(false);
    expect(result.error).toBeInstanceOf(BackendReadinessError);
    expect(result.error.code).toBe("cold_start_timeout");
    expect(isColdStartTimeoutError(result.error)).toBe(true);
    expect(result.error.retryable).toBe(false);
    expect(onWaking).toHaveBeenCalledTimes(1);
    // Bounded: the failure lands at (not beyond) the 90s budget.
    expect(Date.now() - startedAt).toBeLessThanOrEqual(
      READINESS_POLICY.totalBudgetMs + 1000
    );
    expect(probe.mock.calls.length).toBeGreaterThan(1);
    expect(probe.mock.calls.length).toBeLessThan(20);
    // No timers left behind after the budget is exhausted.
    expect(vi.getTimerCount()).toBe(0);
  });

  it("passes a per-attempt timeout that is capped by the remaining budget", async () => {
    const timeouts = [];
    const probe = vi.fn(async ({ timeoutMs }) => {
      timeouts.push(timeoutMs);
      return unavailable(503);
    });
    const coordinator = createReadinessCoordinator({
      probe,
      policy: { totalBudgetMs: 5000, attemptTimeoutMs: 4000, initialDelayMs: 1000 },
    });

    const outcome = settle(coordinator.wait());
    await vi.advanceTimersByTimeAsync(6000);
    const result = await outcome;

    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("cold_start_timeout");
    // t=0 -> 4000ms cap, t=1000 -> 4000ms cap, t=3000 -> only 2000ms
    // of the total budget remains, so the last attempt is clamped.
    expect(timeouts).toEqual([4000, 4000, 2000]);
  });

  it("allows a manual retry after the budget is exhausted", async () => {
    let ready = false;
    const probe = vi.fn(async () => (ready ? ok : unavailable(503)));
    const coordinator = createReadinessCoordinator({ probe });

    const first = settle(coordinator.wait());
    await vi.advanceTimersByTimeAsync(READINESS_POLICY.totalBudgetMs + 1000);
    expect((await first).error.code).toBe("cold_start_timeout");
    const callsAfterFirst = probe.mock.calls.length;

    ready = true;
    await expect(coordinator.wait()).resolves.toEqual({ ready: true });
    expect(probe.mock.calls.length).toBe(callsAfterFirst + 1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("does not retry a non-retryable HTTP status (401/403/404/500) and never shows waking", async () => {
    for (const status of [400, 401, 403, 404, 500]) {
      const probe = vi.fn().mockResolvedValue({
        ready: false,
        retryable: false,
        status,
        reason: "http_error",
        message: `HTTP ${status}`,
      });
      const onWaking = vi.fn();
      const coordinator = createReadinessCoordinator({ probe });

      const outcome = settle(coordinator.wait({ onWaking }));
      await vi.advanceTimersByTimeAsync(0);
      const result = await outcome;

      expect(result.ok).toBe(false);
      expect(result.error.code).toBe("http_error");
      expect(result.error.status).toBe(status);
      expect(result.error.message).toBe(`HTTP ${status}`);
      expect(probe).toHaveBeenCalledTimes(1);
      expect(onWaking).not.toHaveBeenCalled();
      expect(vi.getTimerCount()).toBe(0);
    }
  });

  it("does not mask a genuine HTTP error as a network error", async () => {
    const probe = vi.fn().mockResolvedValue({
      ready: false,
      retryable: false,
      status: 401,
      reason: "http_error",
      message: "Server readiness check failed (HTTP 401).",
    });
    const coordinator = createReadinessCoordinator({ probe });
    const result = await settle(coordinator.wait());

    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("http_error");
    expect(result.error.status).toBe(401);
    expect(result.error.message).not.toMatch(/could not reach|network/i);
    expect(probe).toHaveBeenCalledTimes(1);
  });

  it("treats an unexpected probe exception as a transient network failure", async () => {
    const probe = vi
      .fn()
      .mockRejectedValueOnce(new Error("socket hang up"))
      .mockResolvedValueOnce(ok);
    const coordinator = createReadinessCoordinator({ probe });

    const outcome = settle(coordinator.wait());
    await vi.advanceTimersByTimeAsync(1000);
    await expect(outcome).resolves.toEqual({ ok: true, value: { ready: true } });
    expect(probe).toHaveBeenCalledTimes(2);
  });

  it("does not retry a thrown error that carries a non-retryable HTTP status", async () => {
    const probe = vi.fn().mockRejectedValue({
      response: { status: 500, data: { detail: "internal failure" } },
    });
    const onWaking = vi.fn();
    const coordinator = createReadinessCoordinator({ probe });

    const outcome = settle(coordinator.wait({ onWaking }));
    await vi.advanceTimersByTimeAsync(0);
    const result = await outcome;

    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("http_error");
    expect(result.error.status).toBe(500);
    expect(result.error.message).toBe("internal failure");
    expect(probe).toHaveBeenCalledTimes(1);
    expect(onWaking).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("still retries a thrown error that carries a retryable 503 status", async () => {
    const probe = vi
      .fn()
      .mockRejectedValueOnce({ response: { status: 503, data: {} } })
      .mockResolvedValueOnce(ok);
    const coordinator = createReadinessCoordinator({ probe });

    const outcome = settle(coordinator.wait());
    await vi.advanceTimersByTimeAsync(1000);
    await expect(outcome).resolves.toEqual({ ok: true, value: { ready: true } });
    expect(probe).toHaveBeenCalledTimes(2);
  });
});

describe("createReadinessCoordinator — single-flight and cancellation", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-22T00:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("dedupes concurrent callers into one polling loop and one happy path", async () => {
    const pending = [];
    const probe = vi.fn(
      () =>
        new Promise((resolve) => {
          pending.push(resolve);
        })
    );
    const wakingA = vi.fn();
    const wakingB = vi.fn();
    const coordinator = createReadinessCoordinator({ probe });

    const p1 = coordinator.wait({ onWaking: wakingA });
    const p2 = coordinator.wait({ onWaking: wakingB });
    const out1 = settle(p1);
    const out2 = settle(p2);

    // Both callers are served by a single in-flight probe.
    expect(probe).toHaveBeenCalledTimes(1);

    pending.shift()(unavailable(503));
    await vi.advanceTimersByTimeAsync(1000);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(wakingA).toHaveBeenCalledTimes(1);
    expect(wakingB).toHaveBeenCalledTimes(1);

    pending.shift()(ok);
    await vi.advanceTimersByTimeAsync(0);
    expect(await out1).toEqual({ ok: true, value: { ready: true } });
    expect(await out2).toEqual({ ok: true, value: { ready: true } });
    expect(wakingA).toHaveBeenCalledTimes(1);
    expect(wakingB).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("notifies a caller that joins an already-waking wait", async () => {
    const pending = [];
    const probe = vi.fn(() => new Promise((resolve) => pending.push(resolve)));
    const coordinator = createReadinessCoordinator({ probe });

    const p1 = coordinator.wait();
    pending.shift()(unavailable(503));
    await vi.advanceTimersByTimeAsync(0); // loop is now sleeping between attempts

    const lateWaking = vi.fn();
    const p2 = coordinator.wait({ onWaking: lateWaking });
    expect(lateWaking).toHaveBeenCalledTimes(1);
    expect(probe).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(1000);
    pending.shift()(ok);
    await vi.advanceTimersByTimeAsync(0);

    await expect(p1).resolves.toEqual({ ready: true });
    await expect(p2).resolves.toEqual({ ready: true });
  });

  it("cancels only the caller that aborted; other waiters still resolve", async () => {
    const pending = [];
    const probe = vi.fn(() => new Promise((resolve) => pending.push(resolve)));
    const coordinator = createReadinessCoordinator({ probe });
    const controllerA = new AbortController();

    const outA = settle(coordinator.wait({ signal: controllerA.signal }));
    const outB = settle(coordinator.wait());
    expect(probe).toHaveBeenCalledTimes(1);

    pending.shift()(unavailable(503));
    await vi.advanceTimersByTimeAsync(0);

    controllerA.abort();
    const resultA = await outA;
    expect(resultA.ok).toBe(false);
    expect(isAbortError(resultA.error)).toBe(true);
    expect(resultA.error.code).toBe("aborted");

    // The shared loop keeps going for B.
    await vi.advanceTimersByTimeAsync(1000);
    expect(probe).toHaveBeenCalledTimes(2);
    pending.shift()(ok);
    await vi.advanceTimersByTimeAsync(0);
    await expect(outB).resolves.toEqual({ ok: true, value: { ready: true } });
    expect(vi.getTimerCount()).toBe(0);
  });

  it("stops polling, clears timers, and does not notify wake after the last waiter cancels", async () => {
    const probe = vi.fn().mockResolvedValue(unavailable(503));
    const onWaking = vi.fn();
    const coordinator = createReadinessCoordinator({ probe });
    const controllerA = new AbortController();
    const controllerB = new AbortController();

    const outA = settle(coordinator.wait({ signal: controllerA.signal, onWaking }));
    const outB = settle(coordinator.wait({ signal: controllerB.signal }));
    await vi.advanceTimersByTimeAsync(0);
    expect(probe).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(0); // in sleep

    controllerA.abort();
    controllerB.abort();
    const [resultA, resultB] = await Promise.all([outA, outB]);
    expect(resultA.error.code).toBe("aborted");
    expect(resultB.error.code).toBe("aborted");

    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(120000);
    expect(probe).toHaveBeenCalledTimes(1);
    expect(onWaking).toHaveBeenCalledTimes(1);

    // A fresh call after cancellation starts a new wait and can succeed.
    probe.mockResolvedValueOnce(ok);
    await expect(coordinator.wait()).resolves.toEqual({ ready: true });
    expect(probe).toHaveBeenCalledTimes(2);
  });

  it("rejects an already-aborted caller immediately without starting a probe", async () => {
    const probe = vi.fn().mockResolvedValue(ok);
    const coordinator = createReadinessCoordinator({ probe });
    const controller = new AbortController();
    controller.abort();

    const result = await settle(coordinator.wait({ signal: controller.signal }));
    expect(result.ok).toBe(false);
    expect(result.error.code).toBe("aborted");
    expect(probe).not.toHaveBeenCalled();
  });

  it("ignores exceptions thrown by onWaking and still resolves", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(unavailable(503))
      .mockResolvedValueOnce(ok);
    const coordinator = createReadinessCoordinator({ probe });

    const outcome = settle(
      coordinator.wait({
        onWaking: () => {
          throw new Error("ui exploded");
        },
      })
    );
    await vi.advanceTimersByTimeAsync(1000);
    await expect(outcome).resolves.toEqual({ ok: true, value: { ready: true } });
  });
});

describe("ensureBackendReady — default singleton", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("starts a fresh waiter after settlement (manual retry works)", async () => {
    // Use the real singleton with the axios adapter swapped for a fake backend.
    const originalAdapter = api.defaults.adapter;
    let calls = 0;
    api.defaults.adapter = async (config) => {
      calls += 1;
      if (calls <= 2) {
        return { data: { status: "degraded" }, status: 503, statusText: "Unavailable", headers: {}, config };
      }
      return { data: { status: "ready" }, status: 200, statusText: "OK", headers: {}, config };
    };

    try {
      vi.useFakeTimers();
      const first = settle(ensureBackendReady());
      await vi.advanceTimersByTimeAsync(1000); // 2nd probe -> 503, sleep 2s
      await vi.advanceTimersByTimeAsync(2000); // 3rd probe -> 200
      expect(await first).toEqual({ ok: true, value: { ready: true } });
      expect(calls).toBe(3);

      const second = settle(ensureBackendReady());
      await vi.advanceTimersByTimeAsync(0);
      expect(await second).toEqual({ ok: true, value: { ready: true } });
      expect(calls).toBe(4);
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
      api.defaults.adapter = originalAdapter;
    }
  });
});
