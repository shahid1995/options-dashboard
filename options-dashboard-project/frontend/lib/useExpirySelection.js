"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { getExpiries, isAuthError } from "./api";

/**
 * Loads the expiry list for one symbol and owns its loading/error state.
 *
 * The latest instrument request is authoritative: a response from an older
 * symbol (or an older retry) cannot overwrite the current selection. A
 * non-auth failure is kept separate from session expiry so an authenticated
 * user is not shown a signed-out/disconnected state for a data error.
 */
export function useExpirySelection(symbol, loggedIn, { onAuthError } = {}) {
  const [expiries, setExpiries] = useState([]);
  const [expiry, setExpiry] = useState(null);
  const [expiryError, setExpiryError] = useState(null);
  const [expiryLoading, setExpiryLoading] = useState(false);

  const requestIdRef = useRef(0);
  const inFlightRef = useRef(false);
  const symbolRef = useRef(symbol);
  const onAuthErrorRef = useRef(onAuthError);
  symbolRef.current = symbol;
  onAuthErrorRef.current = onAuthError;

  const loadExpiries = useCallback(async () => {
    const requestedSymbol = symbol;
    // Retry is disabled while loading; this also blocks a duplicate call from
    // racing the same request before React renders the disabled state.
    if (inFlightRef.current) return;

    const requestId = ++requestIdRef.current;
    inFlightRef.current = true;
    setExpiryLoading(true);
    // Keep an existing error visible until the request actually recovers.
    try {
      const data = await getExpiries(requestedSymbol);
      if (requestId !== requestIdRef.current || symbolRef.current !== requestedSymbol) return;
      const nextExpiries = Array.isArray(data?.expiries) ? data.expiries : [];
      setExpiries(nextExpiries);
      setExpiry(nextExpiries[0] ?? null);
      setExpiryError(null);
    } catch (error) {
      if (requestId !== requestIdRef.current || symbolRef.current !== requestedSymbol) return;
      if (isAuthError(error)) {
        setExpiryError(null);
        onAuthErrorRef.current?.();
        return;
      }
      setExpiryError(error?.message || "Expiry list unavailable");
    } finally {
      if (requestId === requestIdRef.current && symbolRef.current === requestedSymbol) {
        inFlightRef.current = false;
        setExpiryLoading(false);
      }
    }
  }, [symbol]);

  useEffect(() => {
    // Invalidate the previous instrument's pending request and clear its
    // selection/error before starting the new instrument's request.
    requestIdRef.current += 1;
    inFlightRef.current = false;
    setExpiries([]);
    setExpiry(null);
    setExpiryError(null);
    setExpiryLoading(false);
    if (!loggedIn) return undefined;
    void loadExpiries();
    return () => {
      requestIdRef.current += 1;
      inFlightRef.current = false;
    };
  }, [loggedIn, symbol, loadExpiries]);

  return {
    expiries,
    expiry,
    expiryError,
    expiryLoading,
    retryExpiries: loadExpiries,
  };
}
