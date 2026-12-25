import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { readFileSync } from "node:fs";
import { createMarketStatusController, normalizeMarketStatusPayload } from "./MarketStatusProvider";
import { MARKET_STATUS_POLL_MS } from "@/lib/marketStatus";

const flush = async () => {
  await Promise.resolve();
  await Promise.resolve();
};

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("MarketStatusProvider controller — polling lifecycle", () => {
  it("runs an initial fetch and preserves the full backend payload", async () => {
    const payload = {
      status: "open",
      open: true,
      source: "upstox",
      message: "Market open",
      trade_date: "2026-08-14",
      tradeDate: "2026-08-14",
      segment: "INDEX_DERIVATIVES",
      session_state: "OPEN",
      checkedAt: "2026-08-14T04:30:00.000Z",
    };
    const fetchStatus = vi.fn().mockResolvedValue(payload);
    const controller = createMarketStatusController({ fetchStatus });
    const updates = [];
    const unsubscribe = controller.subscribe((v) => updates.push(v));

    const stop = controller.startPolling();
    await flush();

    expect(fetchStatus).toHaveBeenCalledTimes(1);
    expect(updates.at(-1)).toEqual(payload);
    expect(updates.at(-1).status).toBe("open");
    stop();
    unsubscribe();
  });

  it("refreshes at the 60s poll interval and updates consumers", async () => {
    const fetchStatus = vi
      .fn()
      .mockResolvedValueOnce({ status: "open", open: true })
      .mockResolvedValueOnce({ status: "closed", open: false, message: "Closed" });
    const controller = createMarketStatusController({ fetchStatus });
    const updates = [];
    const unsubscribe = controller.subscribe((v) => updates.push(v));

    const stop = controller.startPolling();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(1);
    expect(updates.at(-1).status).toBe("open");

    expect(MARKET_STATUS_POLL_MS).toBe(60_000);
    await vi.advanceTimersByTimeAsync(MARKET_STATUS_POLL_MS);
    expect(fetchStatus).toHaveBeenCalledTimes(2);
    expect(updates.at(-1)).toMatchObject({ status: "closed", message: "Closed" });

    stop();
    unsubscribe();
  });

  it("publishes a fail-closed UNKNOWN fallback when a refresh fails", async () => {
    const fetchStatus = vi.fn().mockRejectedValue(new Error("network down"));
    const fixed = new Date("2026-08-14T04:30:00.000Z");
    const controller = createMarketStatusController({ fetchStatus, now: () => fixed });
    const updates = [];
    const unsubscribe = controller.subscribe((v) => updates.push(v));

    const stop = controller.startPolling();
    await flush();

    const value = updates.at(-1);
    expect(value.status).toBe("unknown");
    expect(value.source).toBe("calendar-local");
    expect(value.tradeDate).toBe("2026-08-14");
    expect(value.checkedAt).toBe("2026-08-14T04:30:00.000Z");
    expect(value.message).toMatch(/Could not verify market status/);
    stop();
    unsubscribe();
  });

  it("prevents duplicate requests within one active polling session", async () => {
    let resolveFirst;
    const first = new Promise((resolve) => {
      resolveFirst = resolve;
    });
    const fetchStatus = vi.fn().mockReturnValueOnce(first).mockResolvedValue({ status: "closed" });
    const controller = createMarketStatusController({ fetchStatus });
    const updates = [];
    const unsubscribe = controller.subscribe((v) => updates.push(v));

    const stop = controller.startPolling();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(1);

    // The interval fires while the first request is still in flight.
    await vi.advanceTimersByTimeAsync(MARKET_STATUS_POLL_MS);
    expect(fetchStatus).toHaveBeenCalledTimes(1);

    resolveFirst({ status: "open", open: true });
    await flush();
    expect(updates.at(-1).status).toBe("open");

    // Next interval can fetch again once the in-flight request finished.
    await vi.advanceTimersByTimeAsync(MARKET_STATUS_POLL_MS);
    expect(fetchStatus).toHaveBeenCalledTimes(2);

    stop();
    unsubscribe();
  });

  it("Strict Mode remount: a cancelled session cannot block the second setup's initial fetch", async () => {
    let resolveFirst;
    let resolveSecond;
    const first = new Promise((resolve) => {
      resolveFirst = resolve;
    });
    const second = new Promise((resolve) => {
      resolveSecond = resolve;
    });
    const fetchStatus = vi
      .fn()
      .mockImplementationOnce(() => first)
      .mockImplementationOnce(() => second);
    const controller = createMarketStatusController({ fetchStatus });
    const updates = [];
    const unsubscribe = controller.subscribe((v) => updates.push(v));

    // setup 1
    const stopFirst = controller.startPolling();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(1);

    // Strict Mode cleanup + setup 2 while request 1 is still in flight.
    stopFirst();
    const stopSecond = controller.startPolling();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(2);

    resolveSecond({ status: "closed", open: false, message: "Closed" });
    await flush();
    expect(updates.at(-1)).toMatchObject({ status: "closed", message: "Closed" });

    // The cancelled first response must not overwrite the newer result.
    resolveFirst({ status: "open", open: true, message: "Open" });
    await flush();
    expect(updates.at(-1)).toMatchObject({ status: "closed", message: "Closed" });

    stopSecond();
    unsubscribe();
  });

  it("cancellation prevents a stale response from updating state", async () => {
    let resolve;
    const pending = new Promise((r) => {
      resolve = r;
    });
    const fetchStatus = vi.fn().mockReturnValue(pending);
    const controller = createMarketStatusController({ fetchStatus });
    const updates = [];
    const unsubscribe = controller.subscribe((v) => updates.push(v));

    const stop = controller.startPolling();
    await flush();
    stop();

    resolve({ status: "open", open: true });
    await flush();
    expect(updates).toEqual([]);
    unsubscribe();
  });

  it("an older in-flight poll cannot overwrite a newer result", async () => {
    let resolvePoll;
    let resolveLive;
    const pollPromise = new Promise((r) => {
      resolvePoll = r;
    });
    const livePromise = new Promise((r) => {
      resolveLive = r;
    });
    const fetchStatus = vi
      .fn()
      .mockImplementationOnce(() => pollPromise)
      .mockImplementationOnce(() => livePromise);
    const controller = createMarketStatusController({ fetchStatus });
    const updates = [];
    const unsubscribe = controller.subscribe((v) => updates.push(v));

    const stop = controller.startPolling();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(1);

    // Execution-time live re-check starts while the poll request is pending.
    const live = controller.requestMarketStatus();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(2);

    resolveLive({ status: "closed", open: false, message: "Closed" });
    await live;
    expect(updates.at(-1)).toMatchObject({ status: "closed", message: "Closed" });

    // The older poll response resolves later and must be ignored.
    resolvePoll({ status: "open", open: true, message: "Open" });
    await flush();
    expect(updates.at(-1)).toMatchObject({ status: "closed", message: "Closed" });

    stop();
    unsubscribe();
  });

  it("cleanup clears the timer so no further polling occurs", async () => {
    const fetchStatus = vi.fn().mockResolvedValue({ status: "open", open: true });
    const controller = createMarketStatusController({ fetchStatus });
    const stop = controller.startPolling();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(1);

    stop();
    await vi.advanceTimersByTimeAsync(MARKET_STATUS_POLL_MS * 3);
    expect(fetchStatus).toHaveBeenCalledTimes(1);
  });

  it("a malformed payload cannot make execution-gate status open", async () => {
    expect(normalizeMarketStatusPayload({ status: "open", open: false }).status).toBe("unknown");
    expect(normalizeMarketStatusPayload({ open: true }).status).toBe("unknown");
    expect(normalizeMarketStatusPayload(null).status).toBe("unknown");

    const fetchStatus = vi.fn().mockResolvedValue({ status: "open", open: false });
    const controller = createMarketStatusController({ fetchStatus });
    const updates = [];
    const unsubscribe = controller.subscribe((v) => updates.push(v));
    const stop = controller.startPolling();
    await flush();
    expect(updates.at(-1).status).toBe("unknown");
    stop();
    unsubscribe();
  });
});

describe("single shared market-status polling source", () => {
  it("uses a static getMarketStatus import in the provider", () => {
    const source = readFileSync(new URL("./MarketStatusProvider.js", import.meta.url), "utf8");
    expect(source).toContain('import { getMarketStatus } from "@/lib/api"');
    expect(source).not.toContain('await import("@/lib/api")');
    expect(source).not.toContain("typeof getMarketStatus");
    expect(source).toContain("setInterval(tick, MARKET_STATUS_POLL_MS)");
  });

  it("the Paper page consumes the shared source and has no independent poller", () => {
    const source = readFileSync(new URL("../app/(app)/paper/page.js", import.meta.url), "utf8");
    expect(source).toContain("useMarketStatus");
    expect(source).toContain("refreshMarketStatus");
    // No independent 60s market-status timer and no direct fetch in the page.
    expect(source).not.toContain("setInterval(refreshMarketStatus");
    expect(source).not.toContain("getMarketStatus");
  });

  it("Shell and Paper both read the same context hook", () => {
    const shellSource = readFileSync(new URL("./Shell.js", import.meta.url), "utf8");
    const paperSource = readFileSync(new URL("../app/(app)/paper/page.js", import.meta.url), "utf8");
    expect(shellSource).toContain("useMarketStatus");
    expect(shellSource).toContain("MarketStatusProvider");
    expect(paperSource).toContain("useMarketStatus");
  });
});
