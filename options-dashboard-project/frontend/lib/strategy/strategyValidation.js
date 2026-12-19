// Strategy validation domain: structural checks on legs / strategies.
//
// These validate the canonical leg shape (type, action, strike, qty, expiry,
// premium) and, at execution time, the market/instrument context. Market-open
// validation is a two-layer system: `validateExecution` gives the UI an
// immediate, structured answer (shown in the review panel), while the paper
// trading execution gate re-validates live against the server at the exact
// moment of execution and remains the final authority.
//
// All validators return { valid, issues } so callers can either block or
// surface warnings without throwing. Issue messages are leg-indexed and
// actionable ("Leg 2: Quantity must be at least 1."), never vague.

import {
  MARKET_CLOSED_MSG,
  MARKET_UNKNOWN_MSG,
  contractEligibility,
  segmentForSymbol,
  INDEX_DERIVATIVES,
} from "../marketStatus";

const DYNAMIC_RESOLUTION_PENDING = "Resolving dynamic template contracts…";
const DYNAMIC_RESOLUTION_REQUIRED = "Resolve the dynamic template before executing.";
const DYNAMIC_POSITION_ISSUE = "Dynamic template leg positions are missing or duplicated; re-resolve the template before executing.";

function contractIssueMessage(contract) {
  if (contract?.reason) return `${contract.reason} Paper order was not executed.`;
  return contract?.status === "unknown"
    ? "Unable to verify contract eligibility. Paper order was not executed."
    : "Contract is outside its permitted trading window. Paper order was not executed.";
}

// Structural check for one leg. Expiry is required (every leg the builder
// creates carries one) and the premium must be a finite, non-negative number.
export function validateLeg(leg) {
  const issues = [];
  if (!leg) return { valid: false, issues: ["leg is required"] };
  if (!["call", "put"].includes(leg.type)) issues.push("Option type must be call or put.");
  if (!["buy", "sell"].includes(leg.action)) issues.push("Action must be buy or sell.");
  if (!Number.isFinite(Number(leg.strike)) || !(Number(leg.strike) > 0)) issues.push("Strike must be a positive number.");
  if (!Number.isFinite(Number(leg.qty)) || Number(leg.qty) < 1) issues.push("Quantity must be at least 1.");
  if (!leg.expiry) issues.push("Expiry is missing.");
  const price = Number(leg.price);
  if (!Number.isFinite(price) || price < 0) issues.push("Premium must be a valid non-negative number.");
  return { valid: issues.length === 0, issues };
}

// Structural check for a whole strategy: at least one leg, and every leg valid.
// Each issue is prefixed with its 1-based leg index.
export function validateStrategy(legs) {
  if (!Array.isArray(legs) || legs.length === 0) {
    return { valid: false, issues: ["Strategy must contain at least one leg."] };
  }
  const issues = [];
  legs.forEach((l, i) => {
    validateLeg(l).issues.forEach((msg) => issues.push(`Leg ${i + 1}: ${msg}`));
  });
  return { valid: issues.length === 0, issues };
}

// Chain availability for one leg: the expiry's chain must be loaded and the
// leg's strike must exist in it. Returns [] when the leg is fine.
function chainIssuesForLeg(leg, i, chains, expiries) {
  const issues = [];
  const strikes = chains?.[leg.expiry];
  if (expiries && Array.isArray(expiries) && leg.expiry && !expiries.includes(leg.expiry)) {
    issues.push(`Leg ${i + 1}: Expiry ${leg.expiry} is not available.`);
  }
  if (strikes === undefined) {
    // Only flag missing chain data when we were asked to check it — the
    // builder can still analyze a strategy before every expiry is fetched.
    if (chains) issues.push(`Leg ${i + 1}: Chain data for expiry ${leg.expiry} is not loaded.`);
  } else if (!strikes.includes(Number(leg.strike))) {
    issues.push(`Leg ${i + 1}: Strike ${leg.strike} is not available in the ${leg.expiry} chain.`);
  }
  return issues;
}

// Pre-execution validation: structural checks plus the market/instrument
// context required for execution.
//
//   legs          - the legs to execute
//   marketStatus  - { status: "open" | "closed" | "unknown" } or null/undefined
//                   when status cannot be determined (treated as blocked)
//   chains        - { [expiry]: [strike, ...] } of currently loaded chains
//   expiries      - list of available expiry dates (optional)
//   now           - injectable clock (Date/number/string) for deterministic
//                   contract-cutoff validation; defaults to the current time
//   symbol        - underlying symbol (selects index vs stock derivatives)
//   segment       - explicit segment override (optional)
//
// Market rules: only a verified "open" status passes; closed, unknown or
// missing status all block with the same user-facing messages the execution
// gate uses. The server's verified open status is authoritative for the
// actual session (including announced weekend/holiday special sessions); the
// frontend never overrides it with a generic weekday/holiday/normal-hours
// calendar. Each leg's authoritative expiry is still checked: an expired leg
// or malformed expiry blocks, and an expiring index contract is blocked
// at/after 15:30 IST on its expiry day. The UI uses this to disable the
// review's Execute button; the server-side gate still re-validates at the
// moment of execution.
export function validateExecution(
  legs,
  { marketStatus, chains, expiries, now, symbol, segment } = {}
) {
  const issues = [];
  const structural = validateStrategy(legs);
  issues.push(...structural.issues);

  const status = marketStatus?.status;
  if (status === "open") {
    let clock = new Date();
    if (now instanceof Date) clock = now;
    else if (now !== undefined && now !== null) {
      const parsed = new Date(now);
      if (!Number.isNaN(parsed.getTime())) clock = parsed;
    }
    if (Array.isArray(legs) && legs.length > 0) {
      const resolvedSegment = segment ?? (symbol ? segmentForSymbol(symbol) : INDEX_DERIVATIVES);
      const contract = contractEligibility(clock, {
        symbol,
        segment: resolvedSegment,
        expiries: legs.map((l) => l?.expiry),
      });
      if (!contract.eligible) issues.push(contractIssueMessage(contract));
    }
  } else if (status === "closed") {
    issues.push(MARKET_CLOSED_MSG);
  } else {
    issues.push(MARKET_UNKNOWN_MSG);
  }

  if (chains && Array.isArray(legs)) {
    legs.forEach((l, i) => issues.push(...chainIssuesForLeg(l, i, chains, expiries)));
  }

  return { valid: issues.length === 0, issues };
}

/**
 * Bind dynamic-template resolution results to builder legs by stable
 * `position`. Index-based pairing is intentionally rejected: a missing,
 * duplicated, or inconsistent position must fail closed rather than attach
 * one contract's expiry/strike to another leg.
 */
export function buildDynamicExecutionLegs(legs, resolution) {
  const resolvedLegs = Array.isArray(resolution?.legs) ? resolution.legs : [];
  if (
    !Array.isArray(legs) ||
    legs.length === 0 ||
    resolvedLegs.length === 0 ||
    resolvedLegs.length !== legs.length
  ) {
    return { valid: false, issues: [DYNAMIC_RESOLUTION_REQUIRED] };
  }

  const builderByPosition = new Map();
  for (const leg of legs) {
    const position = leg?.position;
    if (!Number.isInteger(position) || builderByPosition.has(position)) {
      return { valid: false, issues: [DYNAMIC_POSITION_ISSUE] };
    }
    builderByPosition.set(position, leg);
  }

  const resolvedByPosition = new Map();
  for (const resolved of resolvedLegs) {
    const position = resolved?.position;
    if (!Number.isInteger(position) || resolvedByPosition.has(position)) {
      return { valid: false, issues: [DYNAMIC_POSITION_ISSUE] };
    }
    resolvedByPosition.set(position, resolved);
  }

  if (
    builderByPosition.size !== resolvedByPosition.size ||
    [...builderByPosition.keys()].some((position) => !resolvedByPosition.has(position))
  ) {
    return { valid: false, issues: [DYNAMIC_POSITION_ISSUE] };
  }

  return {
    valid: true,
    issues: [],
    legs: legs.map((leg) => {
      const resolved = resolvedByPosition.get(leg.position);
      return {
        ...leg,
        expiry: resolved.resolved_expiry,
        strike: resolved.resolved_strike,
        price: resolved.current_price != null ? resolved.current_price : leg?.price,
      };
    }),
  };
}

/**
 * Dynamic-template execution validation. Fresh resolved contracts replace the
 * builder's saved contract fields; the stale builder chain cache is not used
 * to reject a newly resolved expiry. Missing or inconsistent resolution data
 * fails closed, and the normal execution validation still checks market and
 * contract eligibility at the resolved expiry.
 */
export function validateDynamicTemplateExecution(
  legs,
  { loading, error, resolution, marketStatus, now, symbol, segment } = {}
) {
  if (loading) return { valid: false, issues: [DYNAMIC_RESOLUTION_PENDING] };
  if (error) return { valid: false, issues: [error] };
  if (!["RESOLVED", "RESOLVED_WITH_WARNINGS"].includes(resolution?.status)) {
    return { valid: false, issues: [DYNAMIC_RESOLUTION_REQUIRED] };
  }
  const built = buildDynamicExecutionLegs(legs, resolution);
  if (!built.valid) return built;
  return validateExecution(built.legs, { marketStatus, now, symbol, segment });
}
