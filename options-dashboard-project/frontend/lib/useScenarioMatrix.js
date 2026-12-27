"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { getScenarioMatrix, isAuthError } from "./api";

// One-shot top scenario-matrix loader (ADR-023). Fetches only while enabled
// (Dashboard Analytics view with symbol + expiry selected), resets on
// symbol/expiry change, and exposes a manual reload. Never polls and never
// derives values from useChainFeed.
export function useScenarioMatrix(symbol, expiry, enabled) {
  // Payload entries carry the requested symbol|expiry key so a render where
  // the key changes never exposes the previous symbol/expiry payload, even
  // before the effect runs to clear state.
  const [payloadEntry, setPayloadEntry] = useState(null);
  // Status/flags carry the requested symbol|expiry key too, so a key change
  // cannot expose the previous request's error/auth/loading state on the
  // transition render before the effect runs.
  const [statusEntry, setStatusEntry] = useState(null);
  const [reloadCount, setReloadCount] = useState(0);
  const activeKeyRef = useRef(null);

  useEffect(() => {
    if (!enabled || !symbol || !expiry) {
      activeKeyRef.current = null;
      setPayloadEntry(null);
      setStatusEntry(null);
      return;
    }

    const key = `${symbol}|${expiry}`;
    if (activeKeyRef.current !== key) {
      activeKeyRef.current = key;
      setPayloadEntry(null);
    }

    let cancelled = false;
    // Every request starts from a clean state so a successful retry or a
    // different failure cannot keep an old banner stuck. The page also keeps
    // these matrix-only states inside the analytics panel.
    setStatusEntry({
      key,
      loading: true,
      error: null,
      sessionExpired: false,
      noBrokerToken: false,
    });

    getScenarioMatrix(symbol, expiry).then(
      (data) => {
        if (cancelled) return;
        setPayloadEntry({ key, data });
        setStatusEntry({
          key,
          loading: false,
          error: null,
          sessionExpired: false,
          noBrokerToken: false,
        });
      },
      (err) => {
        if (cancelled) return;
        if (isAuthError(err)) {
          setStatusEntry({
            key,
            loading: false,
            error: null,
            sessionExpired: true,
            noBrokerToken: false,
          });
        } else if (err?.response?.status === 403) {
          setStatusEntry({
            key,
            loading: false,
            error: null,
            sessionExpired: false,
            noBrokerToken: true,
          });
        } else {
          setStatusEntry({
            key,
            loading: false,
            error: err?.message || "Scenario matrix unavailable.",
            sessionExpired: false,
            noBrokerToken: false,
          });
        }
      }
    );

    return () => {
      cancelled = true;
    };
  }, [symbol, expiry, enabled, reloadCount]);

  const reload = useCallback(() => setReloadCount((count) => count + 1), []);

  const requestedKey = enabled && symbol && expiry ? `${symbol}|${expiry}` : null;
  const payload =
    requestedKey && payloadEntry && payloadEntry.key === requestedKey
      ? payloadEntry.data
      : null;
  const statusMatches = !!requestedKey && statusEntry?.key === requestedKey;
  const loading = requestedKey !== null && (!statusMatches || statusEntry.loading);

  return {
    payload,
    loading,
    error: statusMatches ? statusEntry.error : null,
    reload,
    sessionExpired: statusMatches ? statusEntry.sessionExpired : false,
    noBrokerToken: statusMatches ? statusEntry.noBrokerToken : false,
  };
}
