// Pure opening-to-live Dashboard Greek block (ADR-024).
// Opening values are model-derived by the backend and already normalised to
// theta/day and vega per 1 vol point.  Live values are broker values from the
// canonical chain.  No conversion or lot multiplier is applied here.

export const GREEK_CHANGE_COLUMNS = ["delta", "theta", "dvega", "svega"];

const CHAIN_FIELD = {
  delta: "delta",
  theta: "theta",
  dvega: "vega",
  svega: "vega",
};

function finite(value) {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string" && value.trim() !== "") {
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  }
  // null/undefined/booleans are missing, never coerced to zero.
  return null;
}

function positiveFinite(value) {
  const n = finite(value);
  return n != null && n > 0 ? n : null;
}

// IST has no DST; shifting epoch milliseconds by +05:30 and reading the UTC
// date gives the IST calendar date without relying on host timezone data.
export function toIstDateString(value = new Date()) {
  let date = value;
  if (typeof value === "string") {
    if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
    date = new Date(value);
  } else if (typeof value === "number") {
    date = new Date(value);
  }
  if (!date || typeof date.getTime !== "function") return null;
  const ms = date.getTime();
  if (!Number.isFinite(ms)) return null;
  return new Date(ms + 330 * 60 * 1000).toISOString().slice(0, 10);
}

export function roundToStepHalfUp(value, offset = 0) {
  const n = finite(value);
  if (n == null || n <= 0) return null;
  // Trim binary noise before applying the workbook's half-up rule.
  const adjusted = Math.round((n + offset) * 1e6) / 1e6;
  return Math.floor(adjusted / 50 + 0.5) * 50;
}

export function liveAtm(spot) {
  return roundToStepHalfUp(spot);
}

export function openingAtm(spot) {
  return roundToStepHalfUp(spot, 0.001);
}

export function strikeInRange(strike, side, metric, liveAtmValue, openingAtmValue) {
  const s = finite(strike);
  if (s == null) return false;
  if (metric === "svega") {
    if (openingAtmValue == null) return false;
    return side === "CE" ? s >= openingAtmValue - 300 : s <= openingAtmValue + 300;
  }
  if (liveAtmValue == null) return false;
  return side === "CE" ? s >= liveAtmValue - 150 : s <= liveAtmValue + 150;
}

function unavailable(reason) {
  return { available: false, value: null, reason };
}

function cell(value) {
  return { available: true, value, reason: null };
}

function openingMap(baseline) {
  const map = new Map();
  for (const c of baseline?.contracts || []) {
    if (!c || typeof c !== "object") continue;
    const expiry = c.expiry;
    const strike = finite(c.strike);
    const side = c.side;
    if (!expiry || strike == null || (side !== "CE" && side !== "PE")) continue;
    map.set(`${expiry}|${strike}|${side}`, c);
  }
  return map;
}

function openingGroups(baseline) {
  const groups = new Map();
  for (const c of baseline?.contracts || []) {
    if (!c || typeof c !== "object") continue;
    const expiry = c.expiry;
    const strike = finite(c.strike);
    const side = c.side;
    if (!expiry || strike == null || (side !== "CE" && side !== "PE")) continue;
    const key = `${expiry}|${side}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(c);
  }
  return groups;
}

// Accept either the bare chain payload (tests/API) or the useChainFeed wrapper
// `{ chain: payload, lastUpdated, error, mode }`.
function unwrapChain(feed) {
  if (feed && feed.chain && !Array.isArray(feed.chain) && typeof feed.chain === "object") {
    return feed.chain;
  }
  return feed || null;
}

function chainRows(chainPayload) {
  const rows = unwrapChain(chainPayload)?.chain;
  return Array.isArray(rows) ? rows : [];
}

function sideValues(metric, expiry, side, baseline, liveRows, liveAtmValue, openingAtmValue) {
  const type = side === "CE" ? "call" : "put";
  const field = CHAIN_FIELD[metric];
  const inRange = (strike) =>
    strikeInRange(strike, side, metric, liveAtmValue, openingAtmValue);

  // Expected opening contracts in this metric's workbook range.
  const expectedOpening = (baseline.contractsByExpirySide.get(`${expiry}|${side}`) || [])
    .filter((contract) => inRange(contract.strike));

  // Live rows in the same range.  Build a strike map so a missing row is
  // distinguishable from a row whose Greek is genuinely zero.
  const liveByStrike = new Map();
  const liveRowsInRange = [];
  for (const row of liveRows) {
    const strike = finite(row?.strike);
    if (strike == null || !inRange(strike)) continue;
    liveByStrike.set(strike, row);
    liveRowsInRange.push(row);
  }

  if (!expectedOpening.length && !liveRowsInRange.length) {
    return { ok: false, reason: "no_contracts_in_range" };
  }

  // A live contract in range with no usable opening baseline must make the
  // aggregate explicitly unavailable, never a silently understated sum.
  for (const row of liveRowsInRange) {
    const strike = finite(row.strike);
    const key = `${expiry}|${strike}|${side}`;
    const openingContract = baseline.contractsMap.get(key);
    if (!openingContract) {
      return { ok: false, reason: "opening_baseline_missing" };
    }
    if (openingContract.status !== "available") {
      return {
        ok: false,
        reason: openingContract.reason || "opening_greek_unavailable",
      };
    }
  }

  // Every expected opening contract in range must be present in the live
  // response.  Missing input is incomplete, while an explicit 0 is valid.
  for (const contract of expectedOpening) {
    const strike = finite(contract.strike);
    const key = `${expiry}|${strike}|${side}`;
    const liveRow = liveByStrike.get(strike);
    if (!liveRow) {
      return { ok: false, reason: "live_contract_missing" };
    }
    const live = finite(liveRow?.[type]?.[field]);
    if (live == null) {
      return { ok: false, reason: "live_greek_unavailable" };
    }
    const openingContract = baseline.contractsMap.get(key);
    if (!openingContract) {
      return { ok: false, reason: "opening_baseline_missing" };
    }
    if (openingContract.status !== "available") {
      return {
        ok: false,
        reason: openingContract.reason || "opening_greek_unavailable",
      };
    }
    const opening = finite(openingContract?.[field]);
    if (opening == null) {
      return { ok: false, reason: "opening_greek_unavailable" };
    }
    // Accumulate below after all completeness checks pass.
  }

  let liveSum = 0;
  let openingSum = 0;
  for (const contract of expectedOpening) {
    const strike = finite(contract.strike);
    const live = finite(liveByStrike.get(strike)?.[type]?.[field]);
    const opening = finite(baseline.contractsMap.get(`${expiry}|${strike}|${side}`)?.[field]);
    liveSum += live;
    openingSum += opening;
  }
  return { ok: true, liveSum, openingSum };
}

function sideDifference(metric, expiry, isCurrent, side, values) {
  if (!values.ok) return { available: false, value: null, reason: values.reason };
  // Workbook asymmetry: only current-expiry Put Delta is |live sum| - |open sum|.
  if (metric === "delta" && side === "PE" && isCurrent) {
    return cell(Math.abs(values.liveSum) - Math.abs(values.openingSum));
  }
  return cell(values.liveSum - values.openingSum);
}

function metricRow(
  metric,
  expiry,
  isCurrent,
  baseline,
  liveRows,
  liveAtmValue,
  openingAtmValue,
  blockedReason
) {
  if (blockedReason) {
    return {
      call: unavailable(blockedReason),
      put: unavailable(blockedReason),
      diff: unavailable(blockedReason),
    };
  }
  if (metric !== "svega" && baseline.omittedContractCount > 0) {
    return {
      call: unavailable("opening_universe_too_large"),
      put: unavailable("opening_universe_too_large"),
      diff: unavailable("opening_universe_too_large"),
    };
  }
  const call = sideValues(metric, expiry, "CE", baseline, liveRows, liveAtmValue, openingAtmValue);
  const put = sideValues(metric, expiry, "PE", baseline, liveRows, liveAtmValue, openingAtmValue);
  const callCell = sideDifference(metric, expiry, isCurrent, "CE", call);
  const putCell = sideDifference(metric, expiry, isCurrent, "PE", put);
  const diff = callCell.available && putCell.available
    ? cell(callCell.value - putCell.value)
    : unavailable(
        !callCell.available ? callCell.reason : putCell.reason || "call_put_unavailable"
      );
  return { call: callCell, put: putCell, diff };
}

function blockModel(
  expiry,
  isCurrent,
  baseline,
  chainPayload,
  liveAtmValue,
  tradeDate,
  extensionBlockedReason
) {
  const rows = chainRows(chainPayload);
  const hasChain = rows.length > 0;
  const payloadExpiry = unwrapChain(chainPayload)?.expiry_date ?? null;
  const chainMatches = !hasChain || payloadExpiry === expiry;
  const asOf = chainPayload?.lastUpdated || unwrapChain(chainPayload)?.generated_at || null;
  const asOfDate = asOf == null ? null : toIstDateString(asOf);
  const stale = asOfDate != null && tradeDate != null && asOfDate !== tradeDate;
  const staleReason = stale ? "stale_live_data" : null;
  const blockedReason = !chainMatches
    ? "live_chain_expiry_mismatch"
    : !hasChain
      ? null
      : staleReason || extensionBlockedReason;
  const metrics = {};
  for (const metric of GREEK_CHANGE_COLUMNS) {
    if (!chainMatches) {
      const reason = "live_chain_expiry_mismatch";
      metrics[metric] = {
        call: unavailable(reason),
        put: unavailable(reason),
        diff: unavailable(reason),
      };
    } else if (!hasChain) {
      metrics[metric] = metricRow(
        metric,
        expiry,
        isCurrent,
        baseline,
        rows,
        liveAtmValue,
        baseline.openingAtm,
        null
      );
    } else {
      // Stale live data or an incomplete dynamic extension makes dynamic
      // outputs unavailable; static S Vega remains computable when only the
      // extension failed.
      const metricBlocked =
        staleReason ||
        (metric !== "svega" ? extensionBlockedReason : null);
      metrics[metric] = metricRow(
        metric,
        expiry,
        isCurrent,
        baseline,
        rows,
        liveAtmValue,
        baseline.openingAtm,
        metricBlocked
      );
    }
  }
  return {
    expiry,
    isCurrent,
    available: hasChain && chainMatches && !stale,
    stale,
    staleReason,
    asOf,
    asOfDate,
    feedError: chainPayload?.error || unwrapChain(chainPayload)?.error || null,
    mode: chainPayload?.mode || null,
    rows: hasChain ? rows : [],
    metrics,
  };
}

function extensionBlocked(extension, isCurrent, liveAtmValue, openingAtmValue) {
  // The extension state is derived by the hook per canonical live ATM.  It is
  // optional for pure model callers/tests.
  if (!extension || liveAtmValue == null || openingAtmValue == null) return null;
  const required =
    extension.required === true ||
    liveAtmValue - 150 < openingAtmValue - 300 ||
    liveAtmValue + 150 > openingAtmValue + 300;
  if (!required || extension.covered === true) return null;
  if (extension.error) return "dynamic_extension_failed";
  return "dynamic_extension_pending";
}

export function buildGreekChangeModel({
  baseline,
  chains = {},
  liveSpot = null,
  today = undefined,
  extension = null,
}) {
  const currentTradeDate = toIstDateString(today ?? new Date());
  if (!baseline || baseline.status === "unavailable") {
    return {
      status: "unavailable",
      reason: baseline?.reason || "opening_unavailable",
      message: baseline?.message || null,
      pair: baseline?.pair || null,
      opening: baseline?.opening || null,
      tradeDate: baseline?.trade_date || null,
      today: currentTradeDate,
      stale: false,
      liveSpot: null,
      liveAtm: null,
      blocks: [],
    };
  }
  if (!baseline.trade_date) {
    return {
      status: "unavailable",
      reason: "opening_trade_date_unavailable",
      message: "The opening snapshot has no trade date and cannot be verified as current.",
      pair: baseline.pair || null,
      opening: baseline.opening || null,
      tradeDate: null,
      today: currentTradeDate,
      stale: false,
      liveSpot: null,
      liveAtm: null,
      blocks: [],
    };
  }
  if (currentTradeDate && baseline.trade_date !== currentTradeDate) {
    return {
      status: "unavailable",
      reason: "stale_opening_trade_date",
      message: `Opening snapshot is from ${baseline.trade_date}; wait for the ${currentTradeDate} 09:15 IST opening.`,
      pair: baseline.pair || null,
      opening: baseline.opening || null,
      tradeDate: baseline.trade_date,
      today: currentTradeDate,
      stale: true,
      liveSpot: null,
      liveAtm: null,
      blocks: [],
    };
  }
  const pair = baseline.pair;
  const opening = baseline.opening;
  const openingAtmValue = finite(opening?.atm);
  const openingSpot = positiveFinite(opening?.spot);
  if (!pair?.current_expiry || !pair?.next_expiry || openingAtmValue == null || openingSpot == null) {
    return {
      status: "unavailable",
      reason: "opening_metadata_unavailable",
      message: baseline.message || null,
      pair: pair || null,
      opening: opening || null,
      tradeDate: baseline.trade_date,
      today: currentTradeDate,
      stale: false,
      liveSpot: null,
      liveAtm: null,
      blocks: [],
    };
  }
  const contractsMap = openingMap(baseline);
  const contractsByExpirySide = openingGroups(baseline);
  const omittedContractCount = Number(baseline.omitted_contract_count) || 0;
  const resolved = {
    ...baseline,
    openingAtm: openingAtmValue,
    contractsMap,
    contractsByExpirySide,
    omittedContractCount,
  };
  const currentChain = chains[pair.current_expiry] || null;
  const nextChain = chains[pair.next_expiry] || null;
  // One live spot for both expiries: explicit liveSpot (the selected chain's
  // authoritative spot from the panel) wins, then the current-pair feed, then
  // the next-pair feed.  Both expiry blocks use the same spot and ATM.
  const canonicalSpot =
    positiveFinite(liveSpot) ??
    positiveFinite(unwrapChain(currentChain)?.underlying_spot_price) ??
    positiveFinite(unwrapChain(nextChain)?.underlying_spot_price);
  const liveAtmValue = canonicalSpot == null ? null : liveAtm(canonicalSpot);
  const extBlocked = extensionBlocked(extension, true, liveAtmValue, openingAtmValue);

  const current = blockModel(
    pair.current_expiry,
    true,
    resolved,
    currentChain,
    liveAtmValue,
    baseline.trade_date,
    extBlocked
  );
  const next = blockModel(
    pair.next_expiry,
    false,
    resolved,
    nextChain,
    liveAtmValue,
    baseline.trade_date,
    extBlocked
  );
  const anyStale = Boolean(current.stale || next.stale);
  return {
    status: current.available || next.available
      ? "available"
      : anyStale
        ? "stale"
        : "waiting_for_live",
    reason: null,
    message: baseline.message || null,
    pair,
    opening,
    tradeDate: baseline.trade_date,
    today: currentTradeDate,
    stale: Boolean(current.stale || next.stale),
    liveSpot: canonicalSpot,
    liveAtm: liveAtmValue,
    blocks: [current, next],
  };
}
