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

// Expiry normalization for the signature, mirroring the backend exactly.
//
// The backend parses every leg's `expiration_date` with Python's
// `date.fromisoformat` (`paper_amo._iso_or_none`), stores the normalized
// `YYYY-MM-DD` form (`_material_leg`), and REFUSES the AMO when the value does
// not parse. On Python 3.12 that parser accepts these forms and nothing else:
//
//   YYYY-MM-DD        canonical, stored unchanged
//   YYYYMMDD          basic format, stored as YYYY-MM-DD
//   YYYY-Www-D        ISO week date, stored as the calendar date
//   YYYY-Www          ISO week date (Monday), stored as the calendar date
//   YYYYWwwD / YYYYWww  the same two week forms without separators
//
// It rejects partial dates (`YYYY-MM`), ordinal dates (`YYYY-DDD`), unpadded
// fields, datetime strings with a time component, surrounding whitespace and
// impossible dates. `_material_leg` then falls back to the STRIPPED raw text
// for anything it refuses, so the parse itself must see the value untouched:
// `" 2026-W01-5 "` is material as `"2026-W01-5"`, NOT as the canonical date a
// trimmed parse would produce. Normalizing must therefore be symmetric: a form
// Python canonicalizes is signed as its canonical date (one order, one key),
// while a form Python rejects keeps the identity the backend stores, so
// distinct inputs never collapse into one signature.
//
// The UI itself only produces canonical dates (expiries come from the
// backend's `/chains/{symbol}/expiries` list and from `addDays`, both
// `YYYY-MM-DD`; `buildAmoRequest` passes `leg.expiry` through untouched), but
// the signature still mirrors the accepted forms so a value delivered in a
// basic/week spelling can never mint a second key for the same order.
const DAY_MS = 86400000;
const ISO_CALENDAR_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;
const ISO_BASIC_DATE = /^(\d{4})(\d{2})(\d{2})$/;
const ISO_WEEK_DATE = /^(\d{4})-W(\d{2})(?:-(\d))?$/;
const ISO_BASIC_WEEK_DATE = /^(\d{4})W(\d{2})(\d)?$/;

const pad2 = (n) => String(n).padStart(2, "0");

// A UTC date built through setUTCFullYear so years below 100 are not remapped
// to the 1900s by Date's two-digit-year rule. Day 0 means "last day of the
// previous month", which is how month lengths stay leap-year correct.
function utcDate(year, month, day) {
  const d = new Date(0);
  d.setUTCHours(0, 0, 0, 0);
  d.setUTCFullYear(year, month - 1, day);
  return d;
}

function isoDateString(d) {
  return `${String(d.getUTCFullYear()).padStart(4, "0")}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())}`;
}

function validCalendarDate(year, month, day) {
  if (year < 1 || year > 9999 || month < 1 || month > 12 || day < 1) return false;
  return day <= utcDate(year, month + 1, 0).getUTCDate();
}

// ISO weeks are counted Monday-first; week 1 is the week containing Jan 4.
function isoWeeksInYear(year) {
  const dec28 = utcDate(year, 12, 28);
  const weekday = (dec28.getUTCDay() + 6) % 7; // Monday = 0
  const thursday = new Date(dec28.getTime() + (3 - weekday) * DAY_MS);
  const yearStart = utcDate(thursday.getUTCFullYear(), 1, 1);
  return Math.floor((thursday.getTime() - yearStart.getTime()) / DAY_MS / 7) + 1;
}

function isoWeekDateString(year, week, weekday) {
  const jan4 = utcDate(year, 1, 4);
  const jan4Weekday = (jan4.getUTCDay() + 6) % 7; // Monday = 0
  const mondayOfWeek1 = jan4.getTime() - jan4Weekday * DAY_MS;
  return isoDateString(new Date(mondayOfWeek1 + ((week - 1) * 7 + (weekday - 1)) * DAY_MS));
}

// Canonical `YYYY-MM-DD` for every date form the backend accepts, else null.
function backendIsoDate(text) {
  let match = ISO_CALENDAR_DATE.exec(text) || ISO_BASIC_DATE.exec(text);
  if (match) {
    const [year, month, day] = [Number(match[1]), Number(match[2]), Number(match[3])];
    return validCalendarDate(year, month, day)
      ? `${String(year).padStart(4, "0")}-${pad2(month)}-${pad2(day)}`
      : null;
  }
  match = ISO_WEEK_DATE.exec(text) || ISO_BASIC_WEEK_DATE.exec(text);
  if (match) {
    const year = Number(match[1]);
    const week = Number(match[2]);
    const weekday = match[3] ? Number(match[3]) : 1;
    if (year < 1 || year > 9999) return null;
    if (week < 1 || week > isoWeeksInYear(year)) return null;
    if (weekday < 1 || weekday > 7) return null;
    return isoWeekDateString(year, week, weekday);
  }
  return null;
}

// The expiry value the backend will persist, for signature purposes: the
// canonical date when the backend would normalize it, otherwise the raw
// trimmed string (which the backend refuses, so it can never share a key with
// a real order).
function amoSignatureDate(value) {
  if (value === null || value === undefined) return null;
  const text = String(value);
  // Parse the RAW value, exactly like `_iso_or_none(str(value))`: surrounding
  // whitespace makes the backend refuse the spelling, and its fallback is the
  // stripped text. Trimming first would sign `" 2026-W01-5 "` as 2026-01-02, a
  // canonical date the backend never derives from it.
  return backendIsoDate(text) ?? text.trim();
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

// Quantities are integer column values on the backend (`int(...)`). An absent
// value stays null instead of collapsing to 0 (`Number(null)` is 0), so a
// missing quantity can never sign identically to an explicit zero.
function amoSignatureInt(value) {
  if (value === null || value === undefined) return null;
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
      amoSignatureDate(l?.expiration_date),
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

// The timing the review panel must DISPLAY and gate on: exactly the intent
// frozen when the review opened, never the mutable timing selector. An absent
// frozen intent maps to the resolver's regular default, so the panel can never
// show one timing while `resolveReviewedExecution` acts on another.
export function reviewPanelTiming(reviewTiming) {
  return reviewTiming === "amo" ? "amo" : "regular";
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

// The three outcomes a queue response can establish. Only FRESH may be
// announced as a successful queue; only REPLAY may reuse the client order id's
// existing meaning. Everything the response fails to establish is UNCONFIRMED.
export const AMO_QUEUE_OUTCOMES = {
  FRESH: "fresh",
  REPLAY: "replay",
  UNCONFIRMED: "unconfirmed",
};

function amoUnconfirmedNotice(reason) {
  return (
    `StrikeNova could not confirm whether the AMO was queued: ${reason}.` +
    AMO_QUEUE_RETRY_TAIL
  );
}

// A session date is only trustworthy when it is the canonical `YYYY-MM-DD`
// spelling of a real calendar day. A ten-character shape check alone accepts
// 2026-02-30 and 2026-13-01, and trimming to it would accept padded strings and
// timestamps, so both the shape and the calendar are verified.
//
// The calendar check is explicit Gregorian month-length arithmetic, not a
// `Date` round-trip: `Date.UTC` remaps years 0-99 to 1900-1999, so a round-trip
// would reject the otherwise valid four-digit dates 0001-01-01 through
// 0099-12-31. Doing the arithmetic directly also keeps the answer independent
// of locale, local timezone and any normalization of an impossible day into
// the next month.
//
// Supported year domain: the four-digit Gregorian years 0001-9999. Year 0000
// is deliberately not supported, because `YYYY-MM-DD` here labels a real
// paper-trading session and the Gregorian calendar has no year zero, so there
// is no session date to name. Leap years follow the Gregorian rule (a year
// divisible by 4, except centuries not divisible by 400), which keeps
// 2000-02-29 valid and 1900-02-29 invalid.
const CANONICAL_SESSION_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;

const GREGORIAN_MONTH_LENGTHS = [
  31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31,
];

function isGregorianLeapYear(year) {
  return year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
}

function gregorianMonthLength(year, month) {
  return month === 2 && isGregorianLeapYear(year)
    ? 29
    : GREGORIAN_MONTH_LENGTHS[month - 1];
}

function isCanonicalSessionDate(value) {
  if (typeof value !== "string") return false;
  const match = CANONICAL_SESSION_DATE.exec(value);
  if (!match) return false;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  if (year < 1 || month < 1 || month > 12 || day < 1) return false;
  return day <= gregorianMonthLength(year, month);
}

// Classify a successful HTTP queue response by what it actually establishes.
//
// A fresh queue needs BOTH a valid QUEUED status and the session information
// the success message displays: a QUEUED record without a session cannot be
// announced as queued. A recognised lifecycle status is a replay of an
// existing client_order_id, so "AMO queued" would be a lie for
// PROCESSING/FILLED/REJECTED/EXPIRED/CANCELLED. A missing, unknown or
// malformed status (including a non-object response) establishes nothing and
// must never be treated as either success or a verified replay.
export function amoQueueOutcome(order) {
  const status = order?.status;
  if (status === "QUEUED") {
    if (isCanonicalSessionDate(order.session_date)) {
      return { outcome: AMO_QUEUE_OUTCOMES.FRESH, notice: null };
    }
    return {
      outcome: AMO_QUEUE_OUTCOMES.UNCONFIRMED,
      notice: amoUnconfirmedNotice(
        "the response did not name the scheduled session"
      ),
    };
  }
  if (
    typeof status === "string" &&
    Object.prototype.hasOwnProperty.call(AMO_STATUS_LABELS, status)
  ) {
    const label = AMO_STATUS_LABELS[status];
    return {
      outcome: AMO_QUEUE_OUTCOMES.REPLAY,
      notice: `This client order id already identifies an AMO that is now ${label}. Nothing was queued now. ${amoStatusMessage(order)} A new paper AMO needs a new client order id.`,
    };
  }
  return {
    outcome: AMO_QUEUE_OUTCOMES.UNCONFIRMED,
    notice: amoUnconfirmedNotice("the response did not establish the order's state"),
  };
}

// Notice-only view for callers that render text; null means a fresh queue.
export function amoQueueNotice(order) {
  return amoQueueOutcome(order).notice;
}

// Shared explanation for the two ambiguous queue failures, where the client
// cannot know whether the backend committed the AMO before the result was lost.
const AMO_QUEUE_RETRY_TAIL =
  " Submitting the same unchanged ticket again is safe: it reuses the same client order id, so the backend replays the first result instead of queuing a second AMO. Check the Scheduled AMO tab before editing the ticket or submitting a different order — an edited ticket is a different order with a new id and would be queued separately.";

// What the confirm panel says after a failed queue attempt.
//
// A transport failure or a 5xx can happen AFTER the backend committed the AMO
// but BEFORE the client saw the response, so neither may be presented as "not
// queued". A definitive 4xx is a real refusal, so its specific backend message
// is preserved. The caller keeps the existing idempotency key on every failure
// path (see `queueAmo`): that is what makes the retry of the same unchanged
// ticket a replay rather than a duplicate.
export function amoQueueErrorMessage(error) {
  const status = error?.response?.status;
  if (status == null) {
    return (
      "The queue request ended without a response, so the outcome is unknown: this AMO may or may not have been queued in StrikeNova." +
      AMO_QUEUE_RETRY_TAIL
    );
  }
  if (status >= 500) {
    return (
      `The server could not confirm the queue result (HTTP ${status}), so this AMO may already be queued in StrikeNova, and the client could not verify it.` +
      AMO_QUEUE_RETRY_TAIL
    );
  }
  return paperErrorMessage(error);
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

// Status-aware timing metadata for one AMO card. A still-pending record reads
// forward ("Queued for …"), while a terminal record must never read as though
// it were still waiting ("Scheduled for …"). `scheduled_for` is the session
// the AMO was scheduled into and `expires_at` the end of that session's DAY
// validity — neither is a contract-expiry date.
const AMO_CARD_PENDING_TIMING = {
  QUEUED: { lead: "Queued for", validity: "DAY validity ends" },
  PROCESSING: { lead: "Processing from", validity: "DAY validity ends" },
};
const AMO_CARD_TERMINAL_TIMING = { lead: "Scheduled for", validity: "DAY validity to" };

export function amoCardTiming(order) {
  return AMO_CARD_PENDING_TIMING[order?.status] ?? AMO_CARD_TERMINAL_TIMING;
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
