"use client";
import { useMemo } from "react";
import { C } from "@/lib/ui";
import { useChainFeed } from "@/lib/useChainFeed";
import { useOpeningGreeks } from "@/lib/useOpeningGreeks";
import {
  GREEK_CHANGE_COLUMNS,
  buildGreekChangeModel,
} from "@/lib/dashboard/greekChange";

const LABELS = {
  delta: "Delta",
  theta: "Theta",
  dvega: "D Vega",
  svega: "S Vega",
};

const ROWS = ["call", "put", "diff"];

const REASON_LABELS = {
  opening_baseline_missing: "opening baseline contract missing",
  opening_greek_unavailable: "opening Greek unavailable",
  opening_universe_too_large: "opening universe exceeds the request bound",
  live_contract_missing: "live contract missing",
  live_greek_unavailable: "live Greek unavailable",
  no_contracts_in_range: "live ATM unavailable",
  dynamic_extension_pending: "dynamic opening extension pending",
  dynamic_extension_failed: "dynamic opening extension failed",
  live_chain_expiry_mismatch: "live chain has a different expiry",
  stale_live_data: "live chain is from another trade date",
  opening_contracts_unavailable: "opening contracts unavailable",
  opening_input_unavailable: "opening input unavailable",
};

function positiveFinite(value) {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) && n > 0 ? n : null;
}

function usePairFeed(expiry, symbol, enabled) {
  return useChainFeed(symbol, expiry, enabled && !!expiry);
}

// A pair expiry equal to the selected expiry always reuses the surface feed,
// even before its first message: never open a duplicate subscription for it.
function selectedFeedFor(expiry, selectedExpiry, selectedChain, selectedMeta) {
  if (!expiry || expiry !== selectedExpiry) return null;
  return { chain: selectedChain, ...selectedMeta };
}

function reasonLabel(reason) {
  if (!reason) return "unavailable";
  return REASON_LABELS[reason] || reason.replaceAll("_", " ");
}

export default function GreekChangePanel({
  symbol,
  selectedExpiry,
  selectedChain,
  selectedLastUpdated,
  selectedError,
  selectedMode,
}) {
  // The selected chain is the live NIFTY feed the user is watching; its spot
  // is the most authoritative existing live spot for the dynamic ATM.  No
  // extra spot fetch is introduced.
  const selectedSpot = positiveFinite(selectedChain?.underlying_spot_price);
  const opening = useOpeningGreeks(symbol, symbol === "NIFTY", selectedSpot);
  const pair = opening.payload?.pair || null;

  // Both hooks are always called; selected-feed matches are disabled and reuse
  // the chain already owned by OptionChainSurface (ADR-024 feed ceiling).
  const currentExpiry = pair?.current_expiry || null;
  const nextExpiry = pair?.next_expiry || null;
  const selectedCurrent = selectedFeedFor(currentExpiry, selectedExpiry, selectedChain, {
    lastUpdated: selectedLastUpdated,
    error: selectedError,
    mode: selectedMode,
  });
  const selectedNext = selectedFeedFor(nextExpiry, selectedExpiry, selectedChain, {
    lastUpdated: selectedLastUpdated,
    error: selectedError,
    mode: selectedMode,
  });
  const currentExtra = usePairFeed(currentExpiry, symbol, !!pair && !selectedCurrent);
  const nextExtra = usePairFeed(nextExpiry, symbol, !!pair && !selectedNext);

  const currentFeed = selectedCurrent || currentExtra;
  const nextFeed = selectedNext || nextExtra;
  const currentChain = currentFeed?.chain ?? null;
  const nextChain = nextFeed?.chain ?? null;
  const liveSpot =
    selectedSpot ??
    positiveFinite(currentChain?.underlying_spot_price) ??
    positiveFinite(nextChain?.underlying_spot_price);
  const chains = useMemo(() => {
    const out = {};
    if (currentExpiry && currentFeed) out[currentExpiry] = currentFeed;
    if (nextExpiry && nextFeed) out[nextExpiry] = nextFeed;
    return out;
  }, [currentExpiry, nextExpiry, currentFeed, nextFeed]);

  const model = useMemo(
    () =>
      buildGreekChangeModel({
        baseline: opening.payload,
        chains,
        liveSpot,
        today: opening.today,
        extension: opening.extension,
      }),
    [opening.payload, opening.today, opening.extension, chains, liveSpot]
  );

  if (symbol !== "NIFTY") {
    return <Frame><Notice>Opening-to-live Greeks currently supports NIFTY only.</Notice></Frame>;
  }
  if (opening.sessionExpired) {
    return <Frame><Notice tone="error">Session expired. Log in again to view opening Greeks.</Notice></Frame>;
  }
  if (opening.noBrokerToken) {
    return <Frame><Notice tone="error">Connect your broker to view opening Greeks.</Notice></Frame>;
  }
  if (opening.loading && !opening.payload) {
    return <Frame><Notice>Loading 09:15 opening data...</Notice></Frame>;
  }
  if (model.status === "unavailable") {
    return (
      <Frame>
        <Notice tone="error">
          {opening.error || model.message || "Opening-to-live Greeks are unavailable."}
          <Retry onClick={opening.reload} />
        </Notice>
      </Frame>
    );
  }
  if (!model.blocks.length) {
    return <Frame><Notice>Waiting for the current and next expiry pair...</Notice></Frame>;
  }

  const extension = opening.extension || {};
  const showRetry =
    opening.payload?.status !== "complete" ||
    Boolean(opening.extension?.error) ||
    Boolean(opening.error);

  return (
    <Frame>
      <div style={{ display: "flex", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
        <div>
          <h3 style={{ margin: 0, fontSize: 14 }}>Greek change - opening to live</h3>
          <div style={{ color: C.muted, fontSize: 11, marginTop: 3 }}>
            Opening: StrikeNova model from the 09:15 IST first 3-minute candle open.
            Live: broker Greeks. Theta per calendar day; vega per 1 volatility point; no lot multiplier.
          </div>
        </div>
        {showRetry && (
          <Retry onClick={opening.reload} label="Retry opening data" />
        )}
      </div>
      {opening.error && <Notice tone="error">{opening.error}</Notice>}
      {opening.payload?.status === "incomplete" && opening.payload?.reason && (
        <Notice tone="error">
          Opening baseline incomplete: {opening.payload.message || reasonLabel(opening.payload.reason)}.
          Only affected cells are unavailable.
        </Notice>
      )}
      {extension.required && extension.loading && (
        <Notice>
          Extending opening data for live ATM {extension.atm ?? liveSpot}...
        </Notice>
      )}
      {extension.required && extension.error && (
        <Notice tone="error">
          Dynamic opening extension {extension.retrying ? "retrying" : "failed"}: {extension.error}
        </Notice>
      )}
      {model.blocks.map((block) => (
        <Block
          key={block.expiry}
          block={block}
          opening={model.opening}
          tradeDate={model.tradeDate}
        />
      ))}
    </Frame>
  );
}

function Frame({ children }) {
  return (
    <section aria-label="Greek change from opening to live" style={{ border: `1px solid ${C.border}`, borderRadius: 10, background: C.surface, padding: 12, display: "grid", gap: 10 }}>
      {children}
    </section>
  );
}

function Notice({ children, tone }) {
  return <div role={tone === "error" ? "alert" : "status"} style={{ fontSize: 12, color: tone === "error" ? C.red : C.muted }}>{children}</div>;
}

function Retry({ onClick, label = "Retry" }) {
  return (
    <button type="button" onClick={onClick} style={{ marginLeft: 8, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, color: C.gold, cursor: "pointer", fontSize: 11, padding: "3px 8px" }}>
      {label}
    </button>
  );
}

function valueText(cell) {
  if (!cell?.available) return "--";
  const n = cell.value;
  if (n === 0) return "0.00";
  return Math.abs(n) < 0.01 ? n.toFixed(4) : n.toFixed(2);
}

function blockReasons(block) {
  const reasons = new Set();
  for (const metric of GREEK_CHANGE_COLUMNS) {
    const row = block.metrics?.[metric];
    if (!row) continue;
    for (const key of ROWS) {
      const cell = row[key];
      if (cell && !cell.available) reasons.add(cell.reason || "unavailable");
    }
  }
  return [...reasons];
}

function Block({ block, opening, tradeDate }) {
  const reasons = blockReasons(block);
  return (
    <div>
      <div style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap", fontSize: 11, color: C.muted, marginBottom: 4 }}>
        <strong style={{ color: C.text }}>{block.isCurrent ? "Current expiry" : "Next expiry"} - {block.expiry}</strong>
        <span>
          Live as of {block.asOf ? new Date(block.asOf).toLocaleTimeString("en-IN") : "--"}
          {block.mode ? ` - ${block.mode}` : ""}
          {" - "}Opening {tradeDate} 09:15 IST
        </span>
      </div>
      {block.feedError && <div role="alert" style={{ fontSize: 11, color: C.red, marginBottom: 4 }}>Live feed issue: {block.feedError}. Last received data is marked by its as-of time.</div>}
      {block.stale && (
        <Notice tone="error">
          Live data is from {block.asOfDate || "another trade date"}; opening trade date is {tradeDate}. Waiting for current live data.
        </Notice>
      )}
      {block.available ? (
        <div style={{ overflowX: "auto" }}>
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
            <thead>
              <tr style={{ color: C.muted, fontSize: 10.5 }}>
                <th style={{ textAlign: "left", padding: "4px 6px" }}></th>
                {GREEK_CHANGE_COLUMNS.map((key) => (
                  <th key={key} title={key === "dvega" ? "Delta-hedged vega: live-ATM +/-150" : key === "svega" ? "Static vega: opening-ATM +/-300" : "Live-ATM +/-150"} style={{ textAlign: "right", padding: "4px 6px" }}>
                    {LABELS[key]}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {ROWS.map((row) => (
                <tr key={row} style={{ borderTop: `1px solid ${C.border}` }}>
                  <th style={{ textAlign: "left", padding: "5px 6px", color: C.muted, fontWeight: 500 }}>{row === "diff" ? "Diff" : row === "call" ? "Call" : "Put"}</th>
                  {GREEK_CHANGE_COLUMNS.map((key) => {
                    const cell = block.metrics[key][row];
                    return (
                      <td key={key} title={cell.available ? undefined : reasonLabel(cell.reason)} style={{ textAlign: "right", padding: "5px 6px", color: cell.available ? C.text : C.faint, fontVariantNumeric: "tabular-nums" }}>
                        {valueText(cell)}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
          {reasons.length > 0 && (
            <div style={{ fontSize: 10.5, color: C.red, marginTop: 4 }}>
              Unavailable: {reasons.map(reasonLabel).join("; ")}.
            </div>
          )}
        </div>
      ) : !block.stale ? (
        <Notice>Waiting for the live {block.expiry} chain.</Notice>
      ) : null}
      <div style={{ fontSize: 10.5, color: C.faint, marginTop: 3 }}>
        Opening trade date {tradeDate} - Opening spot {Number(opening?.spot).toFixed(2)} - ATM {opening?.atm}. Prices from candle opens, not closes. "--" means unavailable, not zero.
      </div>
    </div>
  );
}
