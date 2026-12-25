"use client";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { getMarketStatus } from "@/lib/api";
import { MARKET_STATUS_POLL_MS, nseCalendarStatus, normalizeMarketStatus } from "@/lib/marketStatus";

/**
 * Single source of truth for GET /paper/market-status.
 *
 * Shell mounts this provider once for the authenticated app shell. The top-bar
 * indicator and the Paper page both consume `useMarketStatus()`, so there is
 * exactly one 60s polling schedule and both views always show the same value.
 *
 * The provider keeps the full backend payload (source, message, segment,
 * session_state, tradeDate, ...) for the Paper page, while `status` is always
 * fail-closed normalized (open / closed / unknown). The status here is
 * informational — the Paper execution gate still re-queries the server live at
 * the moment of execution.
 */

export function normalizeMarketStatusPayload(raw) {
  const status = normalizeMarketStatus(raw);
  if (!raw || typeof raw !== "object") return { status: "unknown" };
  return { ...raw, status };
}

export function buildMarketStatusFallback(now = new Date()) {
  const cal = nseCalendarStatus(now);
  return {
    status: "unknown",
    source: "calendar-local",
    expected: cal.status,
    tradeDate: cal.tradeDate,
    checkedAt: now.toISOString(),
    message: `Could not verify market status with the server. Local calendar expects: ${cal.reason}`,
  };
}

/**
 * React-free polling controller. `MarketStatusProvider` is a thin wrapper
 * around it; tests drive this controller directly with fake timers.
 *
 * - One request in flight per polling session (effect instance).
 * - Each polling session owns its own in-flight lock and cancellation flag, so
 *   a cancelled React Strict Mode instance cannot block the next setup's
 *   initial fetch.
 * - A request that is cancelled or superseded by a newer request cannot
 *   publish state.
 */
export function createMarketStatusController({
  fetchStatus = getMarketStatus,
  now = () => new Date(),
} = {}) {
  let latestRequestId = 0;
  let current = null;
  let listener = null;

  const publish = (value) => {
    current = value;
    if (listener) listener(value);
  };

  async function requestMarketStatus({ isCancelled = () => false } = {}) {
    const requestId = ++latestRequestId;
    let value;
    try {
      const raw = await fetchStatus();
      value = normalizeMarketStatusPayload(raw);
    } catch {
      value = buildMarketStatusFallback(now());
    }
    if (isCancelled() || requestId !== latestRequestId) return null;
    publish(value);
    return value;
  }

  function startPolling() {
    let cancelled = false;
    let inFlight = false;

    const tick = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        await requestMarketStatus({ isCancelled: () => cancelled });
      } finally {
        inFlight = false;
      }
    };

    void tick();
    const timer = setInterval(tick, MARKET_STATUS_POLL_MS);

    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }

  return {
    subscribe(fn) {
      listener = fn;
      return () => {
        if (listener === fn) listener = null;
      };
    },
    get value() {
      return current;
    },
    requestMarketStatus,
    startPolling,
  };
}

const MarketStatusContext = createContext(null);

export function MarketStatusProvider({ children }) {
  const controllerRef = useRef(null);
  if (!controllerRef.current) controllerRef.current = createMarketStatusController();
  const [marketStatus, setMarketStatus] = useState(null);

  useEffect(() => {
    const controller = controllerRef.current;
    const unsubscribe = controller.subscribe(setMarketStatus);
    const stopPolling = controller.startPolling();
    return () => {
      stopPolling();
      unsubscribe();
    };
  }, []);

  // Execution-time live re-check for the Paper gate; updates the shared source
  // so the top bar and Paper page never disagree.
  const refreshMarketStatus = useCallback(
    () => controllerRef.current.requestMarketStatus(),
    []
  );

  const status = marketStatus?.status ?? "unknown";
  const value = useMemo(
    () => ({ marketStatus, status, refreshMarketStatus }),
    [marketStatus, status, refreshMarketStatus]
  );

  return (
    <MarketStatusContext.Provider value={value}>{children}</MarketStatusContext.Provider>
  );
}

export function useMarketStatus() {
  const ctx = useContext(MarketStatusContext);
  if (!ctx) {
    throw new Error("useMarketStatus must be used within MarketStatusProvider");
  }
  return ctx;
}
