"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { getOpeningGreeks, isAuthError } from "./api";
import { liveAtm, toIstDateString } from "./dashboard/greekChange";

export const OPENING_RETRY_DELAY_MS = 30000;
export const MAX_OPENING_RETRIES = 2;
export const EXTENSION_RETRY_DELAY_MS = 5000;
export const MAX_EXTENSION_RETRIES = 2;
export const MAX_RETRY_AFTER_MS = 30000;

const TRANSIENT_PAYLOAD_REASONS = new Set([
  "opening_not_ready",
  "upstream_budget_exhausted",
  "upstream_error",
  "invalid_data",
]);

// A partial opening extension can recover when the broker's transient
// per-contract failures clear, so it uses the same bounded retry path.
const EXTENSION_TRANSIENT_PAYLOAD_REASONS = new Set([
  ...TRANSIENT_PAYLOAD_REASONS,
  "opening_contracts_unavailable",
]);

function contractKey(contract) {
  return `${contract?.expiry}|${contract?.strike}|${contract?.side}`;
}

function mergeContracts(previous, next) {
  const merged = new Map();
  for (const row of previous || []) {
    if (row && typeof row === "object") merged.set(contractKey(row), row);
  }
  for (const row of next || []) {
    if (row && typeof row === "object") merged.set(contractKey(row), row);
  }
  return [...merged.values()];
}

function finiteNumber(value) {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string" && value.trim() !== "") {
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  }
  return null;
}

function baselineSignature(requestKey, payload) {
  if (!requestKey || !payload?.pair?.current_expiry || !payload?.pair?.next_expiry) return null;
  if (!payload?.trade_date) return null;
  const openingAtmValue = finiteNumber(payload.opening?.atm);
  if (openingAtmValue == null) return null;
  return `${requestKey}|${payload.trade_date}|${payload.pair.current_expiry}|${payload.pair.next_expiry}|${openingAtmValue}`;
}

function staticCoverageFor(payload, signature) {
  const openingAtmValue = finiteNumber(payload?.opening?.atm);
  if (signature == null || openingAtmValue == null) return null;
  return {
    sig: signature,
    ceMin: openingAtmValue - 300,
    peMax: openingAtmValue + 300,
  };
}

function extensionSig(requestKey, payload, atm) {
  if (!requestKey || !payload?.trade_date || !payload?.pair?.current_expiry || !payload?.pair?.next_expiry || atm == null) {
    return null;
  }
  return `${requestKey}|${payload.trade_date}|${payload.pair.current_expiry}|${payload.pair.next_expiry}|${atm}`;
}

function parseRetryAfterMs(err) {
  const headers = err?.response?.headers;
  let raw = headers?.["retry-after"] ?? headers?.["Retry-After"];
  if (raw == null && typeof headers?.get === "function") raw = headers.get("retry-after");
  if (raw == null) return null;
  const seconds = Number(raw);
  if (Number.isFinite(seconds) && seconds >= 0) {
    return Math.min(MAX_RETRY_AFTER_MS, Math.max(0, Math.round(seconds * 1000)));
  }
  const date = Date.parse(raw);
  if (Number.isFinite(date)) {
    return Math.min(MAX_RETRY_AFTER_MS, Math.max(0, date - Date.now()));
  }
  return null;
}

function apiErrorMessage(err) {
  const status = err?.response?.status;
  if (status === 429) {
    const retryMs = parseRetryAfterMs(err);
    if (retryMs != null && retryMs > 0) {
      return `Rate limit reached. Try again in ${Math.ceil(retryMs / 1000)}s.`;
    }
    return "Rate limit reached. Please try again shortly.";
  }
  if (!err?.response) {
    return err?.message || "Could not reach the server. Check your connection and try again.";
  }
  return err?.message || "Opening data unavailable.";
}

function isTransientError(err) {
  const status = err?.response?.status;
  if (status == null) return true; // network / timeout
  return status === 429 || status >= 500 || status === 408;
}

function publicationFallbackMessage(reason) {
  if (reason === "upstream_budget_exhausted") {
    return "The market-data request budget is exhausted. Try again later.";
  }
  if (reason === "invalid_data") return "The broker returned invalid opening data.";
  return "The broker opening data could not be fetched.";
}

// One-shot opening baseline plus an extension request only when the live ATM
// moves beyond the currently covered opening universe.  Successful contracts
// are merged, but an existing trade date's opening ATM and expiry pair are
// never relabelled.  Scheduled retries are bounded; manual retry resets the
// bounds.  No polling loop is created.
export function useOpeningGreeks(symbol, enabled, liveSpot = null) {
  const key = enabled && symbol ? symbol : null;
  const [entry, setEntry] = useState(null);
  const [status, setStatus] = useState({
    key: null,
    loading: false,
    error: null,
    sessionExpired: false,
    noBrokerToken: false,
  });
  const [manual, setManual] = useState(0);
  const [today, setToday] = useState(() => toIstDateString(new Date()));
  const [extTick, setExtTick] = useState(0);
  const [extStatus, setExtStatus] = useState({
    sig: null,
    loading: false,
    error: null,
    errorCode: null,
    retrying: false,
  });

  const activeKeyRef = useRef(null);
  const activeDayRef = useRef(null);
  const openingInFlightRef = useRef(false);
  const openingRetryTimerRef = useRef(null);
  const openingRetryCountRef = useRef(0);
  const midnightTimerRef = useRef(null);
  const coverageRef = useRef(null);
  const extSeqRef = useRef(0);
  const extInFlightRef = useRef(null);
  const extRetryTimerRef = useRef(null);
  const extTimerSigRef = useRef(null);
  const extRetryRef = useRef({ sig: null, count: 0 });
  const extTerminalSigRef = useRef(null);
  const mountedRef = useRef(false);
  const liveAtmValue = liveAtm(liveSpot);

  const applyPayload = useCallback((requestKey, payload) => {
    setEntry((current) => {
      const sameKey = current?.key === requestKey;
      if (!sameKey) {
        if (!payload || payload.status === "unavailable") return { key: requestKey, payload };
        return {
          key: requestKey,
          payload: { ...payload, contracts: mergeContracts([], payload.contracts) },
        };
      }
      const previous = current.payload;
      if (!payload || payload.status === "unavailable") {
        // A failed refresh must not erase a valid same-day opening snapshot.
        if (previous?.pair && previous.trade_date === payload?.trade_date) return current;
        return { key: requestKey, payload };
      }
      if (
        !previous?.pair ||
        payload.trade_date !== previous.trade_date ||
        payload.pair?.current_expiry !== previous.pair.current_expiry ||
        payload.pair?.next_expiry !== previous.pair.next_expiry
      ) {
        return {
          key: requestKey,
          payload: { ...payload, contracts: mergeContracts([], payload.contracts) },
        };
      }
      return {
        key: requestKey,
        payload: {
          ...previous,
          ...payload,
          // Preserve the original opening anchor and expiry pair for this
          // trade date; live ATM movement never relabels them.
          opening: previous.opening || payload.opening,
          pair: previous.pair,
          contracts: mergeContracts(previous.contracts, payload.contracts),
        },
      };
    });
  }, []);

  const applyExtensionPayload = useCallback((requestKey, payload) => {
    setEntry((current) => {
      if (!current || current.key !== requestKey) return current;
      const previous = current.payload;
      if (!previous?.pair || !payload?.pair || payload.status === "unavailable") {
        return current;
      }
      if (
        payload.trade_date !== previous.trade_date ||
        payload.pair?.current_expiry !== previous.pair.current_expiry ||
        payload.pair?.next_expiry !== previous.pair.next_expiry
      ) {
        return current;
      }
      return {
        key: requestKey,
        payload: {
          ...previous,
          status: payload.status,
          reason: payload.reason,
          message: payload.message,
          omitted_contract_count: payload.omitted_contract_count,
          failures: payload.failures || previous.failures,
          generated_at: payload.generated_at || previous.generated_at,
          opening: previous.opening,
          pair: previous.pair,
          trade_date: previous.trade_date,
          contracts: mergeContracts(previous.contracts, payload.contracts),
        },
      };
    });
  }, []);

  // Initial opening fetch (one-shot per symbol / manual retry / IST day).
  useEffect(() => {
    if (!key) {
      activeKeyRef.current = null;
      activeDayRef.current = null;
      openingInFlightRef.current = false;
      openingRetryCountRef.current = 0;
      coverageRef.current = null;
      extSeqRef.current += 1;
      extInFlightRef.current = null;
      extTerminalSigRef.current = null;
      extRetryRef.current = { sig: null, count: 0 };
      setEntry(null);
      setStatus({ key: null, loading: false, error: null, sessionExpired: false, noBrokerToken: false });
      return undefined;
    }
    if (activeKeyRef.current !== key || activeDayRef.current !== today) {
      activeKeyRef.current = key;
      activeDayRef.current = today;
      setEntry(null);
      coverageRef.current = null;
      openingRetryCountRef.current = 0;
      extSeqRef.current += 1;
      extInFlightRef.current = null;
      extTerminalSigRef.current = null;
      extRetryRef.current = { sig: null, count: 0 };
      setExtStatus({ sig: null, loading: false, error: null, errorCode: null, retrying: false });
      if (extRetryTimerRef.current) {
        clearTimeout(extRetryTimerRef.current);
        extRetryTimerRef.current = null;
        extTimerSigRef.current = null;
      }
    }
    let cancelled = false;
    if (openingRetryTimerRef.current) {
      clearTimeout(openingRetryTimerRef.current);
      openingRetryTimerRef.current = null;
    }
    openingInFlightRef.current = true;
    setStatus({ key, loading: true, error: null, sessionExpired: false, noBrokerToken: false });

    const scheduleOpeningRetry = (delayMs = OPENING_RETRY_DELAY_MS) => {
      if (cancelled || openingRetryCountRef.current >= MAX_OPENING_RETRIES) return false;
      openingRetryCountRef.current += 1;
      if (openingRetryTimerRef.current) clearTimeout(openingRetryTimerRef.current);
      openingRetryTimerRef.current = setTimeout(() => {
        openingRetryTimerRef.current = null;
        setManual((n) => n + 1);
      }, Math.max(0, delayMs));
      return true;
    };

    getOpeningGreeks(symbol).then(
      (payload) => {
        if (cancelled) return;
        openingInFlightRef.current = false;
        // Reject a cross-day payload from a stale response rather than
        // presenting yesterday's opening baseline as today's.
        if (
          payload?.trade_date &&
          today &&
          payload.trade_date !== today &&
          payload?.pair &&
          payload?.opening
        ) {
          const message = `Opening snapshot is from ${payload.trade_date}; waiting for the ${today} 09:15 IST opening.`;
          setStatus({
            key,
            loading: false,
            error: message,
            sessionExpired: false,
            noBrokerToken: false,
          });
          scheduleOpeningRetry();
          return;
        }
        applyPayload(key, payload);
        const signature = baselineSignature(key, payload);
        if (signature) {
          const base = staticCoverageFor(payload, signature);
          if (!coverageRef.current || coverageRef.current.sig !== signature) {
            coverageRef.current = base;
          }
        }
        if (payload?.reason === "opening_not_ready") {
          setStatus({ key, loading: false, error: null, sessionExpired: false, noBrokerToken: false });
          scheduleOpeningRetry();
          return;
        }
        if (payload?.status === "unavailable" && TRANSIENT_PAYLOAD_REASONS.has(payload.reason)) {
          setStatus({
            key,
            loading: false,
            error: payload.message || publicationFallbackMessage(payload.reason),
            sessionExpired: false,
            noBrokerToken: false,
          });
          scheduleOpeningRetry();
          return;
        }
        openingRetryCountRef.current = 0;
        setStatus({ key, loading: false, error: null, sessionExpired: false, noBrokerToken: false });
      },
      (err) => {
        if (cancelled) return;
        openingInFlightRef.current = false;
        if (isAuthError(err)) {
          setStatus({ key, loading: false, error: null, sessionExpired: true, noBrokerToken: false });
        } else if (err?.response?.status === 403) {
          setStatus({ key, loading: false, error: null, sessionExpired: false, noBrokerToken: true });
        } else {
          setStatus({
            key,
            loading: false,
            error: apiErrorMessage(err),
            sessionExpired: false,
            noBrokerToken: false,
          });
          if (isTransientError(err)) {
            const retryAfter = err?.response?.status === 429 ? parseRetryAfterMs(err) : null;
            scheduleOpeningRetry(retryAfter != null ? retryAfter : OPENING_RETRY_DELAY_MS);
          }
        }
      }
    );
    return () => {
      cancelled = true;
    };
  }, [key, symbol, manual, today, applyPayload]);

  // Roll the IST trade date at midnight so yesterday's opening snapshot is
  // never presented with today's live values.
  useEffect(() => {
    const schedule = () => {
      const now = Date.now();
      const shifted = now + 330 * 60 * 1000;
      const nextMidnightShifted = (Math.floor(shifted / 86400000) + 1) * 86400000;
      const delay = Math.max(1000, nextMidnightShifted - shifted + 50);
      midnightTimerRef.current = setTimeout(() => {
        midnightTimerRef.current = null;
        setToday(toIstDateString(new Date()));
        schedule();
      }, delay);
    };
    schedule();
    return () => {
      if (midnightTimerRef.current) clearTimeout(midnightTimerRef.current);
    };
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (openingRetryTimerRef.current) clearTimeout(openingRetryTimerRef.current);
      if (extRetryTimerRef.current) clearTimeout(extRetryTimerRef.current);
      if (midnightTimerRef.current) clearTimeout(midnightTimerRef.current);
    };
  }, []);

  // Dynamic extension: only when the live ATM's required bounds leave the
  // currently covered universe.  The canonical opening payload (pair/opening
  // ATM) is preserved; only contract coverage is extended.
  useEffect(() => {
    let cancelled = false;
    const payload = entry?.key === key ? entry.payload : null;
    if (
      !key ||
      !payload?.pair ||
      !payload?.trade_date ||
      payload.trade_date !== today ||
      status.loading ||
      status.error ||
      openingInFlightRef.current ||
      status.sessionExpired ||
      status.noBrokerToken
    ) {
      return undefined;
    }
    const openingAtmValue = finiteNumber(payload.opening?.atm);
    const atm = liveAtmValue;
    if (openingAtmValue == null || atm == null) return undefined;
    const baselineSig = baselineSignature(key, payload);
    const currentCoverage =
      coverageRef.current && coverageRef.current.sig === baselineSig
        ? coverageRef.current
        : staticCoverageFor(payload, baselineSig);
    if (!currentCoverage) return undefined;
    const required =
      atm - 150 < currentCoverage.ceMin || atm + 150 > currentCoverage.peMax;
    if (!required) {
      if (extRetryTimerRef.current) {
        clearTimeout(extRetryTimerRef.current);
        extRetryTimerRef.current = null;
        extTimerSigRef.current = null;
      }
      // Moving back inside the covered universe is not a failure; allow a
      // later revisit of an older ATM to retry from a clean bounded state.
      if (extStatus.sig !== null && !extStatus.loading) {
        setExtStatus({ sig: null, loading: false, error: null, errorCode: null, retrying: false });
      }
      return undefined;
    }
    const sig = extensionSig(key, payload, atm);
    if (extRetryTimerRef.current && extTimerSigRef.current !== sig) {
      clearTimeout(extRetryTimerRef.current);
      extRetryTimerRef.current = null;
      extTimerSigRef.current = null;
    }
    // A terminal failure belongs to that exact live ATM; moving to a different
    // ATM (including inverse or repeated movement) starts a fresh bounded
    // attempt instead of staying permanently blocked.
    if (extTerminalSigRef.current && extTerminalSigRef.current !== sig) {
      extTerminalSigRef.current = null;
    }
    if (extInFlightRef.current || extTerminalSigRef.current === sig) return undefined;
    if (extRetryTimerRef.current && extTimerSigRef.current === sig) return undefined;
    if (extRetryRef.current.sig !== sig) {
      extRetryRef.current = { sig, count: 0 };
    }

    const seq = ++extSeqRef.current;
    extInFlightRef.current = { seq, sig };
    setExtStatus({ sig, loading: true, error: null, errorCode: null, retrying: false });

    const failExtension = ({ code, message, transient, retryAfterMs }) => {
      const retryState = extRetryRef.current;
      if (transient && retryState.sig === sig && retryState.count < MAX_EXTENSION_RETRIES) {
        retryState.count += 1;
        const delay = retryAfterMs != null ? retryAfterMs : EXTENSION_RETRY_DELAY_MS;
        setExtStatus({
          sig,
          loading: false,
          error: message,
          errorCode: code,
          retrying: true,
        });
        if (extRetryTimerRef.current) clearTimeout(extRetryTimerRef.current);
        extTimerSigRef.current = sig;
        extRetryTimerRef.current = setTimeout(() => {
          extRetryTimerRef.current = null;
          extTimerSigRef.current = null;
          setExtTick((n) => n + 1);
        }, delay);
      } else {
        extTerminalSigRef.current = sig;
        setExtStatus({
          sig,
          loading: false,
          error: message,
          errorCode: code,
          retrying: false,
        });
      }
    };

    getOpeningGreeks(symbol, liveSpot).then(
      (next) => {
        if (cancelled) return;
        if (extInFlightRef.current?.seq === seq) extInFlightRef.current = null;
        if (!next || next.status === "unavailable") {
          const reason = next?.reason || "extension_unavailable";
          failExtension({
            code: reason,
            message: next?.message || "Dynamic opening extension failed.",
            transient: EXTENSION_TRANSIENT_PAYLOAD_REASONS.has(reason),
          });
          return;
        }
        if (
          !next.pair ||
          next.trade_date !== payload.trade_date ||
          next.pair.current_expiry !== payload.pair.current_expiry ||
          next.pair.next_expiry !== payload.pair.next_expiry
        ) {
          failExtension({
            code: "extension_metadata_mismatch",
            message: "Dynamic opening extension returned a different trade date or expiry pair.",
            transient: false,
          });
          return;
        }
        const omitted = Number(next.omitted_contract_count) || 0;
        if (next.reason === "opening_universe_too_large" || omitted > 0) {
          // Preserve the original snapshot, surface the incomplete extension
          // and never widen coverage on a truncated universe.
          applyExtensionPayload(key, next);
          extTerminalSigRef.current = sig;
          setExtStatus({
            sig,
            loading: false,
            error: next.message || "The required opening universe exceeds the request bound.",
            errorCode: "opening_universe_too_large",
            retrying: false,
          });
          return;
        }
        if (next.status !== "complete" && next.reason !== "opening_contracts_unavailable") {
          if (Array.isArray(next.contracts) && next.contracts.length) {
            applyExtensionPayload(key, next);
          }
          const reason = next.reason || "extension_incomplete";
          failExtension({
            code: reason,
            message: next.message || "Dynamic opening extension was incomplete.",
            transient: EXTENSION_TRANSIENT_PAYLOAD_REASONS.has(reason),
          });
          return;
        }
        // Successful (or per-contract incomplete) extension: selection
        // coverage is now known; missing opening contracts stay explicit in
        // the merged baseline and the panel offers a manual retry because the
        // merged payload reports status "incomplete".
        const baseCoverage =
          coverageRef.current && coverageRef.current.sig === baselineSig
            ? coverageRef.current
            : currentCoverage;
        coverageRef.current = {
          sig: baselineSig,
          ceMin: Math.min(baseCoverage.ceMin, atm - 150),
          peMax: Math.max(baseCoverage.peMax, atm + 150),
        };
        applyExtensionPayload(key, next);
        extRetryRef.current = { sig: null, count: 0 };
        extTerminalSigRef.current = null;
        setExtStatus({ sig, loading: false, error: null, errorCode: null, retrying: false });
      },
      (err) => {
        if (cancelled) return;
        if (extInFlightRef.current?.seq === seq) extInFlightRef.current = null;
        if (isAuthError(err)) {
          setStatus((s) => ({ ...s, loading: false, error: null, sessionExpired: true }));
          setExtStatus({
            sig,
            loading: false,
            error: "Session expired. Log in again to view opening Greeks.",
            errorCode: "auth_expired",
            retrying: false,
          });
          return;
        }
        if (err?.response?.status === 403) {
          setStatus((s) => ({ ...s, loading: false, error: null, noBrokerToken: true }));
          setExtStatus({
            sig,
            loading: false,
            error: "Connect your broker to view opening Greeks.",
            errorCode: "no_broker_token",
            retrying: false,
          });
          return;
        }
        failExtension({
          code: err?.response?.status === 429 ? "rate_limited" : "extension_error",
          message: apiErrorMessage(err),
          transient: isTransientError(err),
          retryAfterMs: err?.response?.status === 429 ? parseRetryAfterMs(err) : null,
        });
      }
    );
    return () => {
      cancelled = true;
      if (extInFlightRef.current?.seq === seq) extInFlightRef.current = null;
    };
  }, [
    key,
    symbol,
    entry,
    liveSpot,
    status.loading,
    status.sessionExpired,
    status.noBrokerToken,
    today,
    manual,
    extTick,
    applyExtensionPayload,
  ]);

  const reload = useCallback(() => {
    openingRetryCountRef.current = 0;
    if (openingRetryTimerRef.current) {
      clearTimeout(openingRetryTimerRef.current);
      openingRetryTimerRef.current = null;
    }
    if (extRetryTimerRef.current) {
      clearTimeout(extRetryTimerRef.current);
      extRetryTimerRef.current = null;
      extTimerSigRef.current = null;
    }
    extInFlightRef.current = null;
    extRetryRef.current = { sig: null, count: 0 };
    extTerminalSigRef.current = null;
    // Force the next request to re-evaluate extension coverage so a manual
    // retry also retries a failed dynamic extension.
    coverageRef.current = null;
    setExtStatus({ sig: null, loading: false, error: null, errorCode: null, retrying: false });
    setManual((n) => n + 1);
  }, []);

  const payload = entry?.key === key ? entry.payload : null;
  const openingAtmValue = finiteNumber(payload?.opening?.atm);
  const atm = liveAtm(liveSpot);
  const extension = {
    required: false,
    covered: true,
    loading: false,
    error: null,
    errorCode: null,
    retrying: false,
    atm: atm ?? null,
  };
  if (
    key &&
    payload?.pair &&
    payload?.trade_date === today &&
    openingAtmValue != null &&
    atm != null &&
    !status.loading
  ) {
    const baselineSig = baselineSignature(key, payload);
    const coverage =
      coverageRef.current && coverageRef.current.sig === baselineSig
        ? coverageRef.current
        : staticCoverageFor(payload, baselineSig);
    if (coverage) {
      const required = atm - 150 < coverage.ceMin || atm + 150 > coverage.peMax;
      extension.required = required;
      extension.covered = !required;
      if (required) {
        const sig = extensionSig(key, payload, atm);
        if (extStatus.sig === sig) {
          extension.loading = Boolean(extStatus.loading);
          extension.error = extStatus.error;
          extension.errorCode = extStatus.errorCode;
          extension.retrying = Boolean(extStatus.retrying);
        }
      }
    }
  }

  return {
    payload,
    loading: !!key && status.key === key && status.loading,
    error: status.key === key ? status.error : null,
    sessionExpired: status.key === key ? status.sessionExpired : false,
    noBrokerToken: status.key === key ? status.noBrokerToken : false,
    reload,
    today,
    extension,
  };
}
