"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { getScenarioMatrix, isAuthError } from "./api";

// One-shot top scenario-matrix loader (ADR-023). Fetches only while enabled
// (Dashboard Analytics view with symbol + expiry selected), resets on
// symbol/expiry change, and exposes a manual reload. Never polls and never
// derives values from useChainFeed.
export function useScenarioMatrix(symbol, expiry, enabled) {
  const [payload, setPayload] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [noBrokerToken, setNoBrokerToken] = useState(false);
  const [reloadCount, setReloadCount] = useState(0);
  const activeKeyRef = useRef(null);

  useEffect(() => {
    if (!enabled || !symbol || !expiry) {
      activeKeyRef.current = null;
      setPayload(null);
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
      setPayload(null);
      setSessionExpired(false);
      setNoBrokerToken(false);
    }

    let cancelled = false;
    setLoading(true);
    setError(null);

    getScenarioMatrix(symbol, expiry).then(
      (data) => {
        if (cancelled) return;
        setPayload(data);
        setLoading(false);
        setError(null);
      },
      (err) => {
        if (cancelled) return;
        setLoading(false);
        if (isAuthError(err)) {
          setSessionExpired(true);
          setError(null);
        } else if (err?.response?.status === 403) {
          setNoBrokerToken(true);
          setError(null);
        } else {
          setError(err?.message || "Scenario matrix unavailable.");
        }
      }
    );

    return () => {
      cancelled = true;
    };
  }, [symbol, expiry, enabled, reloadCount]);

  const reload = useCallback(() => setReloadCount((count) => count + 1), []);

  return { payload, loading, error, reload, sessionExpired, noBrokerToken };
}
