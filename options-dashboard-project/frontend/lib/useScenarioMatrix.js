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
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [noBrokerToken, setNoBrokerToken] = useState(false);
  const [reloadCount, setReloadCount] = useState(0);
  const activeKeyRef = useRef(null);

  useEffect(() => {
    if (!enabled || !symbol || !expiry) {
      activeKeyRef.current = null;
      setPayloadEntry(null);
      setLoading(false);
      setError(null);
      setSessionExpired(false);
      setNoBrokerToken(false);
      return;
    }

    const key = `${symbol}|${expiry}`;
    if (activeKeyRef.current !== key) {
      // A different symbol/expiry must never show the previous payload.
      activeKeyRef.current = key;
      setPayloadEntry(null);
    }

    let cancelled = false;
    setLoading(true);
    setError(null);
    // Every request starts from a clean auth state so a successful retry or a
    // different failure cannot keep an old banner stuck. The page also keeps
    // these matrix-only states inside the analytics panel.
    setSessionExpired(false);
    setNoBrokerToken(false);

    getScenarioMatrix(symbol, expiry).then(
      (data) => {
        if (cancelled) return;
        setPayloadEntry({ key, data });
        setLoading(false);
        setError(null);
        setSessionExpired(false);
        setNoBrokerToken(false);
      },
      (err) => {
        if (cancelled) return;
        setLoading(false);
        if (isAuthError(err)) {
          setSessionExpired(true);
          setNoBrokerToken(false);
          setError(null);
        } else if (err?.response?.status === 403) {
          setSessionExpired(false);
          setNoBrokerToken(true);
          setError(null);
        } else {
          setSessionExpired(false);
          setNoBrokerToken(false);
          setError(err?.message || "Scenario matrix unavailable.");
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

  return { payload, loading, error, reload, sessionExpired, noBrokerToken };
}
