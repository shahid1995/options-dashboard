"use client";
import { useEffect, useRef, useState } from "react";
import { getChain, chainWsUrl, chainWsProtocols, isAuthError } from "./api";

const POLL_INTERVAL_MS = 5000;
const NO_DATA_TIMEOUT_MS = 8000; // Bounded wait before treating an open-but-silent socket as failed

// Live chain feed: tries the backend websocket first and falls back to HTTP
// polling if it can't connect. Reports auth expiry via `sessionExpired`.
export function useChainFeed(symbol, expiry, enabled) {
  const [chain, setChain] = useState(null);
  const [lastUpdated, setLastUpdated] = useState(null);
  const [error, setError] = useState(null);
  const [mode, setMode] = useState(null); // "live" | "polling"
  const [sessionExpired, setSessionExpired] = useState(false);
  const [noBrokerToken, setNoBrokerToken] = useState(false);
  const [noBrokerMessage, setNoBrokerMessage] = useState(null);
  const chainRef = useRef(null);
  // Track whether HTTP endpoint already determined the auth state
  const authStateDetermined = useRef(false);

  useEffect(() => {
    setChain(null);
    chainRef.current = null;
    setError(null);
    setNoBrokerToken(false);
    setNoBrokerMessage(null);
    if (!enabled || !symbol || !expiry) return;

    let cancelled = false;
    let ws = null;
    let pollTimer = null;
    let noDataTimer = null;
    let gotWsData = false;
    let pollingFallback = false;

    const onData = (data) => {
      if (cancelled) return;
      setChain(data);
      chainRef.current = data;
      setLastUpdated(new Date());
      setError(null);
      setNoBrokerToken(false);
      setNoBrokerMessage(null);
    };

    const poll = () => {
      getChain(symbol, expiry)
        .then(onData)
        .catch((e) => {
          if (cancelled) return;
          if (isAuthError(e)) {
            setSessionExpired(true);
            authStateDetermined.current = true;
            clearInterval(pollTimer);
          } else if (e?.response?.status === 403) {
            // 403 = valid StrikeNova session but no usable market-data token
            // (no broker token/Analytics Token, or an invalid Analytics Token).
            setNoBrokerToken(true);
            setNoBrokerMessage(e?.response?.data?.detail || null);
            authStateDetermined.current = true;
            clearInterval(pollTimer);
          } else {
            setError(e.message);
          }
        });
    };

    const startPolling = () => {
      if (cancelled || pollTimer) return;
      pollingFallback = true;
      setMode("polling");
      poll();
      pollTimer = setInterval(poll, POLL_INTERVAL_MS);
    };

    try {
      ws = new WebSocket(chainWsUrl(symbol, expiry), chainWsProtocols());
      ws.onmessage = (event) => {
        if (cancelled || pollingFallback) return;
        if (typeof event.data !== "string" || event.data.trim() === "") {
          // Empty keep-alives are not option-chain data.
          return;
        }
        let parsed;
        try {
          parsed = JSON.parse(event.data);
        } catch (e) {
          // Malformed JSON does not count as usable data.
          return;
        }
        if (
          !parsed ||
          typeof parsed !== "object" ||
          !Array.isArray(parsed.chain) ||
          parsed.chain.length === 0
        ) {
          // Irrelevant or empty payloads do not count as usable option-chain data.
          return;
        }
        gotWsData = true;
        if (noDataTimer) { clearTimeout(noDataTimer); noDataTimer = null; }
        setMode("live");
        onData(parsed);
      };
      ws.onclose = (event) => {
        if (noDataTimer) { clearTimeout(noDataTimer); noDataTimer = null; }
        if (cancelled) return;
        if (pollingFallback) return;
        if (event.code === 4401) {
          // Phase A fix: If HTTP endpoint already determined the auth state,
          // respect it.  Otherwise default to sessionExpired (backward compat).
          if (!authStateDetermined.current) {
            setSessionExpired(true);
          }
        } else {
          startPolling();
        }
      };
      ws.onerror = () => {
        if (noDataTimer) { clearTimeout(noDataTimer); noDataTimer = null; }
        if (!cancelled && !gotWsData) startPolling();
      };
      noDataTimer = setTimeout(() => {
        if (cancelled || gotWsData) return;
        if (noDataTimer) { noDataTimer = null; }
        pollingFallback = true;
        if (ws) { try { ws.close(); } catch (e) {} }
        startPolling();
      }, NO_DATA_TIMEOUT_MS);
    } catch (e) {
      startPolling();
    }

    return () => {
      cancelled = true;
      if (noDataTimer) { clearTimeout(noDataTimer); noDataTimer = null; }
      if (ws) ws.close();
      if (pollTimer) clearInterval(pollTimer);
    };
  }, [symbol, expiry, enabled]);

  return { chain, lastUpdated, error, mode, sessionExpired, noBrokerToken, noBrokerMessage };
}
