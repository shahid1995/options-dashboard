// Pure helpers for the Phase 5.0 server-authoritative paper portfolio.
//
// The backend decides fills, positions, cash and realized P&L; these helpers
// only shape that state for the UI and build idempotent request payloads.
// Nothing here ever decides that an order filled or that cash changed.

// Unique idempotency key for executions/exits. Two calls never collide, so a
// double click / browser retry submits the SAME key and the backend replays
// the original result instead of executing twice.
export function makeClientOrderId(prefix = "exec") {
  const rand =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID().replace(/-/g, "")
      : `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;
  return `${prefix}-${rand}`.slice(0, 64);
}

// Backend PositionOut -> the position shape the paper UI renders.
// action is derived from the signed net quantity (BUY = +, SELL = −).
export function toFrontendPosition(p) {
  return {
    positionId: p.id,
    id: `pos-${p.id}`,
    symbol: p.symbol,
    type: p.option_type,
    strike: p.strike,
    expiry: p.expiry,
    action: p.net_quantity >= 0 ? "buy" : "sell",
    qty: Math.abs(p.net_quantity),
    lotSize: p.lot_size,
    entryPremium: p.average_entry_price,
    avgEntryPrice: p.average_entry_price,
    realizedPnl: p.realized_pnl,
    strategyName: p.strategy_tag ?? "Custom",
    executionId: p.strategy_execution_id,
    status: p.status,
    openedAt: p.opened_at,
  };
}

// Mark-to-market P&L for a position at a market price, in the same convention
// as the backend: long = (price − avg) × qty × lot, short = (avg − price) ×
// qty × lot. Returns null when no market mark is available (never 0 — 0 is a
// valid P&L, not a missing one).
export function unrealizedPnl(position, ltp) {
  if (ltp == null) return null;
  const dir = position.action === "buy" ? 1 : -1;
  return dir * (ltp - position.entryPremium) * position.lotSize * position.qty;
}

// Exit-quantity validation for the UI (the backend is the final authority).
export function validateExitQuantity(position, qty) {
  if (!Number.isInteger(qty) || qty <= 0) {
    return { ok: false, error: "Exit quantity must be a positive whole number of lots." };
  }
  if (qty > position.qty) {
    return { ok: false, error: `Only ${position.qty} lot(s) available to exit.` };
  }
  return { ok: true };
}

// Human-readable fallback per structured backend error code (§32). The
// backend sends "CODE: message" details; we surface the human part and never
// expose internal stack traces.
const ERROR_DEFAULTS = {
  MARKET_CLOSED: "Market is closed. Paper order was not executed.",
  MARKET_UNKNOWN: "Unable to verify market status. Order was not executed.",
  CHAIN_DATA_MISSING: "Required market data is not available. Paper order was not executed.",
  BULK_EXIT_CHAIN_DATA_MISSING: "Required market data is not available. No position was closed.",
  INVALID_QUANTITY: "Invalid quantity.",
  POSITION_NOT_FOUND: "Position not found.",
  INSUFFICIENT_POSITION: "Not enough quantity available to exit.",
  INVALID_STATE_TRANSITION: "This action is not allowed in the current state.",
  DUPLICATE_REQUEST: "This request was already processed.",
  EXECUTION_FAILED: "The paper order could not be executed.",
};

export function paperErrorMessage(error) {
  const detail = error?.response?.data?.detail ?? error?.message;
  if (typeof detail === "string" && detail) {
    const match = detail.match(/^([A-Z_]+):\s*([\s\S]*)$/);
    if (match && ERROR_DEFAULTS[match[1]]) return match[2] || ERROR_DEFAULTS[match[1]];
    return detail;
  }
  return ERROR_DEFAULTS.EXECUTION_FAILED;
}

// Portfolio summary -> display values, tolerating a missing/unavailable
// backend payload (loading/empty states).
export function portfolioDisplay(portfolio) {
  const summary = portfolio?.summary ?? {};
  const round2 = (v) => (v == null ? null : Math.round(v * 100) / 100);
  return {
    startingCash: round2(summary.starting_cash ?? 500000),
    availableCash: round2(summary.available_cash ?? null),
    investedValue: round2(summary.invested_value ?? 0),
    realizedPnl: round2(summary.realized_pnl ?? 0),
    unrealizedPnl: summary.unrealized_pnl == null ? null : round2(summary.unrealized_pnl),
    totalPnl: round2(summary.total_pnl ?? summary.realized_pnl ?? 0),
    openPositionCount: summary.open_position_count ?? 0,
    openStrategyCount: summary.open_strategy_count ?? 0,
  };
}

// Whether trading buttons are enabled, based on the market-status badge.
// Informational only — the backend re-validates at execution time.
export function canTrade(marketStatus) {
  return marketStatus?.status === "open";
}

// Map one builder leg to the backend's execution-leg payload. Shared by the
// immediate execution and the AMO requests so the two can never drift apart;
// AMO-only fields (limit_price) are added by the caller.
function buildLegPayload(l, { symbol, lotSize, multiplier }) {
  return {
    symbol,
    expiration_date: l.expiry,
    strike_price: l.strike,
    option_type: l.type,
    action: l.action,
    quantity: l.qty * multiplier,
    lot_size: lotSize,
  };
}

// Build the idempotent strategy-execution request from the builder state.
export function buildExecutionRequest({ symbol, strategy, legs, lotSize, multiplier, startingCapital }) {
  return {
    client_order_id: makeClientOrderId("exec"),
    symbol,
    strategy_tag: strategy?.name ?? "Custom",
    strategy_id: strategy?.id ?? null,
    starting_capital: startingCapital,
    legs: legs.map((l) => buildLegPayload(l, { symbol, lotSize, multiplier })),
  };
}

// ---- Issue #160: paper After Market Orders (AMO) ----
// A paper AMO is queued in StrikeNova's own durable store and simulated at the
// next verified session. `limitPrices` maps leg id -> the LIMIT price the user
// confirmed. Stage 1 is LIMIT-only with DAY validity, so both are fixed here
// rather than exposed as separate order attributes.
//
// Preconditions on the caller: an AMO needs at least one leg and a positive
// LIMIT price for every leg (a blank one is omitted, never invented), and the
// AMO timing must be unblocked — `queueAmo` checks both before building this
// request, and the backend re-validates both again before writing a row.
// `clientOrderId` is the already-resolved idempotency key (see
// `amoIdempotencyKey`). This builder NEVER mints one: the key is derived from
// the ticket's material contents by the caller, so there is exactly one
// key-minting path and no generated id is ever discarded. A request built
// without it carries `client_order_id: null` and is only usable to compute a
// signature.
export function buildAmoRequest({
  symbol,
  strategy,
  legs,
  lotSize,
  multiplier,
  startingCapital,
  limitPrices,
  clientOrderId,
}) {
  return {
    client_order_id: clientOrderId ?? null,
    symbol,
    strategy_tag: strategy?.name ?? "Custom",
    strategy_id: strategy?.id ?? null,
    starting_capital: startingCapital,
    order_type: "LIMIT",
    time_in_force: "DAY",
    // A blank limit is omitted rather than sent as a number: never invent a
    // price on the user's behalf, and let the backend reject the request.
    // The typed value is sent as-is: the backend owns the instrument's tick
    // size and rejects an off-tick limit, so rounding here could only make the
    // queued price differ from the one the user confirmed.
    legs: legs.map((l) => {
      const leg = buildLegPayload(l, { symbol, lotSize, multiplier });
      const limit = Number(limitPrices?.[l.id]);
      if (Number.isFinite(limit) && limit > 0) leg.limit_price = limit;
      return leg;
    }),
  };
}

// Identity of the ticket a per-leg LIMIT price was entered for. A limit may
// only survive while every material field of that leg is unchanged: changing
// the underlying, expiry, strike, side or quantity (or the lot size/multiplier
// that scales it into an order quantity) makes it a different ticket, so the
// old price must never be carried over.
export function amoLegIdentity(leg, { symbol, lotSize, multiplier } = {}) {
  return JSON.stringify([
    symbol ?? null,
    leg?.expiry ?? null,
    leg?.type ?? null,
    leg?.strike ?? null,
    leg?.action ?? null,
    (leg?.qty ?? 0) * (multiplier ?? 1),
    lotSize ?? null,
  ]);
}

// Reconcile the leg id -> LIMIT price map against the current legs.
//
// `identities` records the identity each entered price belongs to, so an
// unchanged leg keeps exactly what the user typed (including a blank), while a
// changed identity — or a newly added leg — is re-seeded from that leg's OWN
// current chain price (blank when there is none). Removed legs are dropped, so
// a stale price can never reappear on a recycled or unrelated instrument.
export function reconcileAmoLimits({
  prices,
  identities,
  legs,
  legIdentity,
  legPrice,
}) {
  const nextPrices = {};
  const nextIdentities = {};
  for (const leg of legs ?? []) {
    const id = leg.id;
    if (id == null) continue;
    const identity = legIdentity(leg);
    nextIdentities[id] = identity;
    if (
      identities?.[id] === identity &&
      Object.prototype.hasOwnProperty.call(prices ?? {}, id)
    ) {
      nextPrices[id] = prices[id];
    } else {
      const price = legPrice(leg);
      nextPrices[id] = price == null ? "" : String(price);
    }
  }
  return { prices: nextPrices, identities: nextIdentities };
}

// Structural equality of two leg id -> LIMIT price maps. Used so a
// reconciliation that changes nothing never re-renders the builder.
export function sameAmoLimitPrices(a, b) {
  const left = a ?? {};
  const right = b ?? {};
  const keys = Object.keys(right);
  return (
    Object.keys(left).length === keys.length &&
    keys.every((key) => left[key] === right[key])
  );
}

// Per-field normalization shared by the signature below: text is compared the
// way the backend normalizes it (`strip()` first), so a stray space can never
// make the same ticket look materially different.
function amoSignatureText(value, transform) {
  if (value === null || value === undefined) return null;
  const text = String(value).trim();
  return transform ? transform(text) : text;
}

// Prices are compared at the precision the backend persists: `request_material`
// rounds every price to 6 dp (`round(float(x), 6)`), so two values that differ
// only below that precision are the SAME ticket and must reuse their key.
function amoSignaturePrice(value) {
  if (value === null || value === undefined) return null;
  const n = Number(value);
  // Never sign a non-numeric value into an equality it does not have: keep it
  // raw so distinct inputs stay distinct (the backend rejects the request).
  return Number.isFinite(n) ? Number(n.toFixed(6)) : value;
}

// Quantities are integer column values on the backend (`int(...)`).
function amoSignatureInt(value) {
  const n = Number(value);
  return Number.isFinite(n) ? Math.trunc(n) : value;
}

// Material-contents signature of a built AMO request (the idempotency key is
// deliberately excluded). Two requests with the same signature are the same
// ticket, so a network retry may reuse the key and let the backend replay the
// first result. Any material edit — underlying, leg, strike, expiry, side,
// quantity or limit — changes the signature, so retrying after an edit sends a
// FRESH key and can never replay the previously reviewed order.
//
// The strategy metadata and starting capital ARE material: the backend persists
// them on the AMO row (and carries them into the execution it simulates later),
// so two tickets differing only in strategy tag/id or starting capital must not
// share a key — otherwise the backend would replay the earlier queued AMO.
export function amoRequestSignature(request) {
  // Field-by-field mirror of the backend's `request_material`: same field
  // order and same normalization (symbol trimmed/uppercased, falsy strategy tag
  // -> "Custom", prices rounded to 6 dp, option type uppercased, action
  // lowercased, quantities integer). Symmetry matters both ways: anything the
  // backend persists as material changes the signature (so an edited ticket can
  // never replay an old AMO), and anything the backend normalizes away does not
  // mint a fresh key for an equivalent ticket.
  return JSON.stringify([
    amoSignatureText(request?.symbol, (s) => s.toUpperCase()),
    request?.strategy_tag || "Custom",
    request?.strategy_id ?? null,
    amoSignaturePrice(request?.starting_capital),
    request?.order_type ?? null,
    request?.time_in_force ?? null,
    (request?.legs ?? []).map((l) => [
      amoSignatureText(l?.symbol, (s) => s.toUpperCase()),
      amoSignatureText(l?.expiration_date),
      amoSignaturePrice(l?.strike_price),
      amoSignatureText(l?.option_type, (s) => s.toUpperCase()),
      amoSignatureText(l?.action, (s) => s.toLowerCase()),
      amoSignatureInt(l?.quantity),
      amoSignatureInt(l?.lot_size),
      amoSignaturePrice(l?.limit_price),
    ]),
  ]);
}

// Resolve the idempotency key for an AMO request. The previous key is reused
// only while the request's material contents are unchanged (a network retry of
// the same ticket, so the backend replays it); every material edit mints a new
// key, so an edited ticket can never replay the original AMO.
export function amoIdempotencyKey(previous, request) {
  const signature = amoRequestSignature(request);
  if (previous?.id && previous.signature === signature) {
    return { signature, id: previous.id };
  }
  return { signature, id: makeClientOrderId("amo") };
}

// Route a confirmed review to exactly one handler from its resolved intent.
// `invalidated` routes NOWHERE: the review must be closed and re-opened, so an
// AMO-reviewed ticket can never fall through to the immediate-execution handler
// and is never converted into a regular order.
export function dispatchReviewedConfirm(resolution, { queueAmo, confirmExecute } = {}) {
  if (resolution?.action === "amo") return queueAmo?.();
  if (resolution?.action === "regular") return confirmExecute?.();
  return undefined;
}

// Shown whenever an open AMO review must be abandoned because the market state
// changed underneath it. Never suggests the ticket was queued or traded.
export const AMO_REVIEW_INVALIDATED_MSG =
  "The market state changed while this review was open, so the reviewed AMO is no longer valid and the review was closed. Nothing was queued or traded — review the ticket again to choose an execution timing.";

// The single verified-closed test shared by the AMO selector, the review gate
// and the confirm resolution: only a SERVER status literally verified as
// `closed` makes AMO timing available. An `unknown`, missing, stale or errored
// read is NOT closed, so none of them can offer, review or confirm an AMO.
export function amoMarketVerifiedClosed({ marketStatus, marketStatusError = false } = {}) {
  return !marketStatusError && marketStatus?.status === "closed";
}

// The one AMO limit predicate: every leg must carry a LIMIT price above 0.
// Both the queue action and the review panel's execute eligibility call this,
// so the panel can never enable confirmation for limits the queue would refuse.
// An empty list is vacuously complete here — the queue action rejects it on
// `legs.length` before this check, and `structural.valid` already blocks the
// panel's execute button, exactly as before this helper existed.
export function amoLimitsPresent(legs, limitPrices) {
  const prices = limitPrices ?? {};
  return (legs ?? []).every((leg) => Number(prices[leg.id]) > 0);
}

// Resolve what a CONFIRMED review should actually do, from the timing frozen
// when the review opened — never from the mutable current selection.
//
// An AMO review is valid only while the server still verifies the market as
// closed: if it reopened, or the status can no longer be verified, the intent
// is `invalidated` (close the review, require a new one) rather than falling
// back to an immediate execution or a silent conversion to a regular order.
// A regular review resolves to `regular` and continues through its own gate.
export function resolveReviewedExecution({ reviewTiming, marketStatus, marketStatusError = false }) {
  if (reviewTiming !== "amo") {
    return { action: "regular", reason: "reviewed-as-regular" };
  }
  if (!amoMarketVerifiedClosed({ marketStatus, marketStatusError })) {
    return {
      action: "invalidated",
      reason: marketStatusError || !marketStatus ? "market-status-unverifiable" : "market-not-closed",
    };
  }
  return { action: "amo", reason: "market-closed" };
}

// Lifecycle labels for a queued paper AMO. QUEUED/PROCESSING are pending —
// nothing has filled. FILLED is the only state that produced a simulated
// paper fill; REJECTED/EXPIRED/CANCELLED never mutated positions or cash.
export const AMO_STATUS_LABELS = {
  QUEUED: "Queued",
  PROCESSING: "Processing",
  FILLED: "Filled",
  REJECTED: "Rejected",
  EXPIRED: "Expired",
  CANCELLED: "Cancelled",
};

// What a queue response means when the record is NOT freshly queued. A
// replayed client_order_id returns the existing AMO in whatever lifecycle state
// it has reached, so "AMO queued" would be a lie for PROCESSING/FILLED/
// REJECTED/EXPIRED/CANCELLED. Returns null only for a record that really is
// QUEUED now (the caller's own queued copy applies).
export function amoQueueNotice(order) {
  if (order?.status === "QUEUED") return null;
  if (!order?.status) return null;
  const label = AMO_STATUS_LABELS[order.status] ?? order.status;
  return `This client order id already identifies an AMO that is now ${label}. Nothing was queued now. ${amoStatusMessage(order)} A new paper AMO needs a new client order id.`;
}

// One-line explanation of what a given AMO state means for the user. Never
// implies an exchange order or a guaranteed fill.
export function amoStatusMessage(order) {
  const status = order?.status;
  const session = order?.session_date ?? "the scheduled session";
  switch (status) {
    case "QUEUED":
      // A session check that found the limits unmet requeues the row as QUEUED
      // with this code (an EXPIRED row always carries the DAY-validity code),
      // so the explanation belongs here. The raw code itself is never shown.
      if (order?.failure_code === "AMO_LIMIT_NOT_MET") {
        return `Still queued in StrikeNova for ${session}. Not executed: a session check found the limit conditions were not met, so it stays queued until that session's close and may stay unfilled.`;
      }
      return `Queued in StrikeNova for ${session}. Not executed: it is simulated only at that session, and only if the limit conditions hold — it may stay unfilled and expires at that session's close.`;
    case "PROCESSING":
      return `Being simulated for ${session}. Cancellation is no longer accepted; it will not fill if the limits are not met.`;
    case "FILLED":
      return `Filled as a simulated paper trade at ${session}. Positions, cash and journal were updated at the fill.`;
    case "REJECTED":
      return "Not filled. No position, cash or journal change was made.";
    case "EXPIRED":
      return `Expired at the close of ${session} without filling. No position, cash or journal change was made.`;
    case "CANCELLED":
      return "Cancelled before processing. It will never fill.";
    default:
      return "Paper AMO record.";
  }
}

// Build the idempotent position-exit request (quantity in lots).
export function buildExitRequest(qty) {
  return { client_order_id: makeClientOrderId("exit"), quantity: qty };
}

// Build the idempotent BULK exit request (EXIT STRATEGY / EXIT ALL). One key
// covers the WHOLE operation: a retry/double-submit replays the original
// result instead of closing anything twice.
export function buildBulkExitRequest(prefix = "exit-all") {
  return { client_order_id: makeClientOrderId(prefix) };
}

// Group the open positions (frontend shape from toFrontendPosition) by
// strategy execution so the UI can offer one EXIT STRATEGY per group.
// Standalone positions (no execution id) form their own group without a
// strategy button. Approximate current value = |qty| × lot × LTP (mark-based,
// informational only — the backend decides the final fill prices).
export function openStrategyGroups(positionsWithLtp) {
  const map = new Map();
  for (const p of positionsWithLtp ?? []) {
    const key = p.executionId ?? "standalone";
    let g = map.get(key);
    if (!g) {
      g = {
        executionId: key === "standalone" ? null : p.executionId,
        strategyName: key === "standalone" ? "Standalone" : p.strategyName ?? "Custom",
        positions: [],
        value: 0,
        hasMarks: true,
        unrealized: 0,
      };
      map.set(key, g);
    }
    g.positions.push(p);
    if (p.currentLtp == null) {
      g.hasMarks = false;
    } else {
      g.value += Math.abs(p.currentLtp) * (p.lotSize ?? 0) * p.qty;
      g.unrealized += p.unrealizedPnl ?? 0;
    }
  }
  return Array.from(map.values()).map((g) => ({
    ...g,
    value: g.hasMarks ? Math.round(g.value * 100) / 100 : null,
    unrealized: g.hasMarks ? Math.round(g.unrealized * 100) / 100 : null,
    isStrategy: g.executionId != null,
  }));
}

// ---- Phase 5.2.1: strategy filter over ACTIVE positions ---------------------
//
// The filter is built dynamically from the currently-open strategy
// executions (never hard-coded). Its unique identity is the strategy
// EXECUTION id — selecting a strategy filters by strategy_execution_id, not
// by name string, symbol, strike or option type.

// Dropdown options: [{ executionId, strategyName, count }] — one per open
// strategy execution (count = number of open legs/positions it owns).
export function strategyFilterOptions(positionsWithLtp) {
  const groups = openStrategyGroups(positionsWithLtp).filter((g) => g.isStrategy);
  return groups.map((g) => ({
    executionId: g.executionId,
    strategyName: g.strategyName,
    count: g.positions.length,
  }));
}

// Filter the active positions to ONE strategy execution (or all when
// executionId is null/undefined — "All Open Positions"). The comparison is
// always against the position's strategy_execution_id.
export function filterPositionsByStrategy(positionsWithLtp, executionId) {
  if (executionId == null) return positionsWithLtp ?? [];
  return (positionsWithLtp ?? []).filter((p) => p.executionId === executionId);
}

// Shape a backend BulkExitOut into the display object the result banner uses.
export function bulkExitDisplay(result) {
  const r = result ?? {};
  const failed = (r.positions ?? []).filter((p) => p.status !== "EXITED");
  return {
    scope: r.scope ?? "ACCOUNT",
    status: r.status ?? "FAILED",
    requestedCount: r.requested_count ?? 0,
    exitedCount: r.exited_count ?? 0,
    failedCount: r.failed_count ?? failed.length,
    totalRealizedPnl: r.total_realized_pnl ?? 0,
    cashChange: r.cash_change ?? 0,
    positions: r.positions ?? [],
    groups: r.groups ?? [],
    errors: r.errors ?? [],
    duplicated: r.duplicated ?? false,
  };
}
