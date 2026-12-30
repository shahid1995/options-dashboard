/**
 * GEX Phase 7.6 — Live Snapshot Capture Hook
 *
 * Connects useChainFeed → captureGexSnapshot → GexRingBuffer → persistence.
 *
 * Flow:
 *   1. Chain data arrives from useChainFeed (3–5s intervals)
 *   2. When capture interval elapsed: create snapshot via captureGexSnapshot
 *   3. Validate snapshot via validateGexSnapshot
 *   4. Push to ring buffer
 *   5. Optionally persist to backend
 *   6. Expose analytics via computeGexAnalytics
 *
 * No trading signals. No BUY/SELL logic.
 * Snapshot capture is opt-in: returns null buffer if not enabled.
 */

"use client";

import { useEffect, useRef, useState, useCallback } from "react";
import { captureGexSnapshot, GexRingBuffer, validateGexSnapshot, DEFAULT_MAX_SNAPSHOTS, DEFAULT_SNAPSHOT_INTERVAL_MS } from "./calculations/gexHistory";
import { computeGexAnalytics } from "./calculations/gexAnalytics";
import { spotSweep, findGammaWalls } from "./calculations/gexPhase72";
import { reconstructChainRows } from "./calculations/gexHistory";
import { loadSnapshots, saveSnapshot } from "./gexPersistence";

/**
 * Hook for capturing GEX snapshots from the live chain feed.
 *
 * @param {object|null} chain — chain data from useChainFeed
 * @param {object} options
 * @param {string} [options.symbol] — underlying symbol (default: chain.symbol)
 * @param {string} [options.valuationDate] — ISO YYYY-MM-DD for DTE (default: today)
 * @param {boolean} [options.persistToBackend=true] — whether to persist snapshots
 * @param {boolean} [options.loadHistory=true] — whether to load historical snapshots on mount
 * @param {number} [options.bufferSize] — ring buffer max size
 * @param {number} [options.captureIntervalMs] — capture interval
 * @param {boolean} [options.enableSweep=false] — run Phase 7.2 spot sweep at capture time
 * @returns {{ buffer: GexRingBuffer|null, analytics: object|null, captureCount: number, latestSnapshot: object|null }}
 */
export function useGexCapture(chain, options = {}) {
  const {
    symbol = null,
    expiry = null,
    valuationDate = null,
    persistToBackend = true,
    loadHistory = true,
    bufferSize = DEFAULT_MAX_SNAPSHOTS,
    captureIntervalMs = DEFAULT_SNAPSHOT_INTERVAL_MS,
    enableSweep = false,
  } = options;

  const bufferRef = useRef(null);
  const [analytics, setAnalytics] = useState(null);
  const [captureCount, setCaptureCount] = useState(0);
  const [latestSnapshot, setLatestSnapshot] = useState(null);
  const [loaded, setLoaded] = useState(false);
  const prevInstrumentRef = useRef(`${symbol ?? ""}|${expiry ?? ""}`);

  // Initialize ring buffer
  useEffect(() => {
    bufferRef.current = new GexRingBuffer(bufferSize, captureIntervalMs);
  }, [bufferSize, captureIntervalMs]);

  // Invalidate any capture from a previous instrument when the symbol changes.
  useEffect(() => {
    const instrument = `${symbol ?? ""}|${expiry ?? ""}`;
    if (prevInstrumentRef.current === instrument) return;
    prevInstrumentRef.current = instrument;
    bufferRef.current = new GexRingBuffer(bufferSize, captureIntervalMs);
    setLatestSnapshot(null);
    setAnalytics(null);
    setCaptureCount(0);
    setLoaded(false);
  }, [symbol, expiry, bufferSize, captureIntervalMs]);

  // Load historical snapshots on mount
  useEffect(() => {
    if (!loadHistory || !symbol || loaded) return;

    const instrument = `${symbol ?? ""}|${expiry ?? ""}`;
    let cancelled = false;
    (async () => {
      try {
        const snapshots = await loadSnapshots(symbol, { limit: bufferSize, expiry });
        const selectedSymbol = String(symbol).toUpperCase();
        const matching = Array.isArray(snapshots)
          ? snapshots.filter((snapshot) => {
              if (!snapshot || typeof snapshot !== "object") return false;
              const snapshotSymbol = snapshot.symbol ?? snapshot.underlying ?? null;
              if (snapshotSymbol == null || String(snapshotSymbol).toUpperCase() !== selectedSymbol) {
                return false;
              }
              if (expiry != null) {
                const snapshotExpiry = snapshot.expiry ?? snapshot.expiry_date ?? null;
                if (snapshotExpiry !== expiry) return false;
              }
              return true;
            })
          : [];
        // A late history response must never replace a live capture that has
        // already landed for this instrument. Persisted snapshots only seed
        // an empty buffer; the live capture remains the authoritative value.
        const buf = bufferRef.current;
        if (!cancelled && matching.length > 0 && buf && prevInstrumentRef.current === instrument && buf.size() === 0) {
          buf.load(matching);
          setCaptureCount(buf.size());
          // Compute analytics from loaded history
          const result = computeGexAnalytics(buf, { valuationDate });
          setAnalytics(result);
        }
      } catch {
        // Backend unavailable — start fresh
      } finally {
        if (!cancelled) setLoaded(true);
      }
    })();

    return () => { cancelled = true; };
  }, [symbol, expiry, loadHistory, bufferSize, valuationDate, loaded]);

  // Capture snapshots from chain data
  useEffect(() => {
    if (!chain || !bufferRef.current) return;

    const instrument = `${symbol ?? chain?.symbol ?? "NIFTY"}|${expiry ?? ""}`;
    let cancelled = false;
    const buf = bufferRef.current;
    if (!buf.shouldCapture()) return;

    const spot = chain.underlying_spot_price;
    if (!spot || !Number.isFinite(spot) || spot <= 0) return;

    // Reject a payload that belongs to a different instrument or expiry than
    // the current selection. During a transition the previous chain can still
    // be passed for one render, and it must never be captured or persisted
    // under the new instrument.
    if (symbol != null && chain.symbol !== symbol) return;
    if (expiry != null && chain.expiry_date !== expiry) return;

    const effectiveSymbol = symbol ?? chain.symbol ?? "NIFTY";
    const now = new Date();

    // Create snapshot
    const snapshot = captureGexSnapshot(chain, spot, now, {
      symbol: effectiveSymbol,
      valuationDate: valuationDate ?? now.toISOString().slice(0, 10),
    });

    if (!snapshot) return;

    // Optional: Phase 7.2 sweep enrichment
    if (enableSweep) {
      try {
        const chainRows = reconstructChainRows(snapshot);
        const valuation = valuationDate ?? now.toISOString().slice(0, 10);
        const sweep = spotSweep(chainRows, {
          spot,
          symbol: effectiveSymbol,
          valuationDate: valuation,
        });
        if (sweep && sweep.status !== "unavailable") {
          snapshot.sweepData = {
            gammaFlipSpot: sweep.gammaFlip.primaryFlip?.crossingSpot ?? null,
            gammaFlipDistancePct: sweep.gammaFlip.distanceFromSpotPct ?? null,
            gammaFlipDirection: sweep.gammaFlip.primaryFlip?.direction ?? null,
            callWallStrikes: (sweep.gammaWalls.callWalls ?? []).map((w) => w.strike),
            putWallStrikes: (sweep.gammaWalls.putWalls ?? []).map((w) => w.strike),
            sweepStatus: sweep.status,
          };
        }
      } catch {
        // Sweep failed — continue without sweep data
      }
    }

    // Validate
    const validation = validateGexSnapshot(snapshot);
    if (!validation.valid) {
      console.warn("[GEX] Snapshot validation failed:", validation.issues);
      return;
    }

    // Push to ring buffer
    if (cancelled || prevInstrumentRef.current !== instrument) return;
    buf.push(snapshot);
    setCaptureCount(buf.size());
    setLatestSnapshot(snapshot);

    // Compute analytics
    const result = computeGexAnalytics(buf, { valuationDate });
    setAnalytics(result);

    // Persist to backend (fire-and-forget)
    if (persistToBackend) {
      saveSnapshot(snapshot).catch(() => {});
    }
    return () => { cancelled = true; };
  }, [chain, symbol, expiry, valuationDate, persistToBackend]);

  return {
    buffer: bufferRef.current,
    analytics,
    captureCount,
    latestSnapshot,
  };
}
