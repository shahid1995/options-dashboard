import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";

// The builder's timing selector stays mutable while a review is open, and the
// review panel is ONE component reused for both timings. The panel used to read
// `reviewTiming ?? orderTiming`, so flipping the selector could make a
// regular-frozen review render the AMO limits/gate (or the reverse) while
// `executeReviewed` still dispatched from the frozen intent. The page has no DOM
// harness (a client component that fetches on mount), so the wiring is pinned at
// the source level; the projection, resolver and message classification
// behaviour is unit-tested in `lib/portfolio.test.js`.
const source = readFileSync(new URL("./page.js", import.meta.url), "utf8");

function region(startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  expect(start, `missing ${startMarker}`).toBeGreaterThan(-1);
  const end = source.indexOf(endMarker, start);
  expect(end, `missing ${endMarker}`).toBeGreaterThan(start);
  return source.slice(start, end);
}

describe("review panel timing is the frozen review intent", () => {
  const panelCall = region("<ReviewPanel", "queueError={amoQueueError}");
  const openReview = region("const openReview = () => {", "const cancelReview");
  const executeReviewed = region("const executeReviewed = () => {", "// Phase 6.9: V2 execution path");

  it("passes the frozen intent to the panel through the shared projection", () => {
    expect(panelCall).toContain("timing={reviewPanelTiming(reviewTiming)}");
  });

  it("no longer falls back to the mutable builder selector", () => {
    expect(panelCall).not.toContain("orderTiming");
    expect(panelCall).not.toContain("??");
  });

  it("freezes the intent when the review opens and dispatches from it", () => {
    expect(openReview).toContain('setReviewTiming(orderTiming === "amo" ? "amo" : "regular");');
    expect(openReview).toContain("setReviewOpen(true);");
    // The confirm path never re-reads the (still mutable) selector.
    expect(executeReviewed).toContain(
      "resolveReviewedExecution({ reviewTiming, marketStatus, marketStatusError })"
    );
    expect(executeReviewed).not.toContain("orderTiming");
  });

  it("refuses an invalidated AMO review instead of converting it to a regular order", () => {
    expect(executeReviewed).toContain('if (action === "invalidated") {');
    // The notice lives in the shared cleanup helper the branch calls, so the
    // confirm path cannot drift from the invalidation effect.
    expect(executeReviewed).toContain("invalidateAmoReview();");
    expect(executeReviewed.indexOf("action === \"invalidated\"")).toBeLessThan(
      executeReviewed.indexOf("dispatchReviewedConfirm(")
    );
  });
});

// Low-severity finding: "can the confirm action queue while the next session is
// unresolved?". The gate and its explanation live in the panel, and `queueAmo`
// re-checks the same predicate because the confirm button sits outside the
// disabled builder action row.
describe("confirm button is disabled while the next session is unresolved", () => {
  const panel = region("function ReviewPanel({", "const capital = useMemo(");
  const button = region("onClick={onExecute}", "</button>");
  const amoBlockedGuard = region("if (amoBlocked) {", "const limits = amoLimitPricesRef.current");

  it("gates an AMO panel on a resolved, non-errored session (never on market hours)", () => {
    expect(panel).toContain("const sessionReady = Boolean(amoSession) && !amoSessionError;");
    expect(panel).toContain("const gateOpen = isAmo ? sessionReady : marketOpen;");
    expect(button).toContain("disabled={executeDim}");
    expect(button).toContain('"Queue Paper AMO"');
  });

  // The session gate is the AMO's own; a regular execution re-checks market
  // hours live (`assertMarketOpen`) and the backend enforces its own gate, so a
  // closed/unverified market read must not lock the confirm button for it.
  it("keeps regular execution open and applies the gate to AMO only", () => {
    expect(panel).toContain("const executeGateClosed = isAmo && !gateOpen;");
    expect(panel).toContain("const executeDim = !canExecute || executeGateClosed;");
    expect(button).not.toContain("disabled={!canExecute || !gateOpen}");
  });

  it("explains the disabled state with the session error or the pending resolution", () => {
    expect(panel).toContain('amoSessionError || "The next verified session is still being resolved"');
  });

  it("re-checks the same block before posting the AMO", () => {
    expect(amoBlockedGuard).toContain(
      '"The next verified session could not be resolved, so no AMO was queued."'
    );
    expect(amoBlockedGuard).toContain("return;");
  });
});

// Low-severity finding: `executeReviewed` dropped the promise returned by
// `dispatchReviewedConfirm`, so a rejection escaping either async handler became
// an unhandled rejection with no visible outcome.
describe("a confirm handler that rejects is surfaced, never left unhandled", () => {
  const executeReviewed = region("const executeReviewed = () => {", "// Phase 6.9: V2 execution path");

  it("handles the rejection of the dispatched promise", () => {
    expect(executeReviewed).toContain("Promise.resolve(");
    expect(executeReviewed).toContain(
      "dispatchReviewedConfirm({ action }, { queueAmo, confirmExecute })"
    );
    expect(executeReviewed).toContain(").catch((e) => {");
  });

  it("routes auth to the existing expiry path and everything else somewhere visible", () => {
    expect(executeReviewed).toContain("if (isAuthError(e)) {");
    expect(executeReviewed).toContain("setSessionExpired(true);");
    expect(executeReviewed).toContain('if (action === "amo") {');
    expect(executeReviewed).toContain("setAmoQueueError(amoQueueErrorMessage(e));");
    expect(executeReviewed).toContain("alert(paperErrorMessage(e));");
    // Never swallowed into the console instead of the UI.
    expect(executeReviewed).not.toContain("console.");
  });
});

// Low-severity finding: the queue/cancel confirmation rendered in BOTH the
// ticket column and the AMO view once the page switched tabs.
describe("the AMO notice renders in exactly one place", () => {
  it("keeps the ticket-column copy but hides it while the AMO tab is open", () => {
    expect(source).toContain('{amoNotice && builderTab !== "amo" && (');
    expect(source.split("{amoNotice &&").length - 1).toBe(2);
  });

  it("keeps the same message visible from the AMO tab after a queue", () => {
    expect(source).toContain('setBuilderTab("amo");');
    const amoView = region('{builderTab === "amo" && (', "No scheduled AMOs");
    expect(amoView).toContain("{amoNotice && (");
  });
});

// Low-severity finding: the review button spelled the same busy/locked state as
// three nested ternaries.
describe("the review button's state is named, not a nested ternary", () => {
  it("derives busy/locked flags once and uses them for every visual", () => {
    expect(source).toContain("const actionBusy = orderInFlight || reviewOpen;");
    expect(source).toContain("const actionLocked = actionBusy || orderGateClosed;");
    const button = region("onClick={openReview}", "{orderActionLabel}");
    expect(button).toContain("disabled={actionLocked}");
    expect(button).toContain(
      'cursor: actionBusy ? "default" : orderGateClosed ? "not-allowed" : "pointer",'
    );
    expect(button).toContain("opacity: actionLocked ? 0.5 : 1,");
  });
});

// A transport failure or 5xx can lose the result after the backend committed the
// AMO. The message must not claim nothing was queued, and the existing
// idempotency key must survive the failure so a same-ticket retry replays it.
describe("ambiguous queue failure keeps the ticket and its idempotency key", () => {
  const queueAmo = region("const queueAmo = async () => {", "// Cancel is only offered for QUEUED");
  const catchStart = queueAmo.indexOf("} catch (e) {");
  const catchEnd = queueAmo.indexOf("// A replayed client order id");
  expect(catchStart, "missing queueAmo inner catch").toBeGreaterThan(-1);
  expect(catchEnd, "missing replay branch").toBeGreaterThan(catchStart);
  const catchBlock = queueAmo.slice(catchStart, catchEnd);

  it("keeps the frozen-intent gate before anything is posted", () => {
    expect(queueAmo).toContain('if (reviewTiming !== "amo") return;');
    expect(queueAmo).toContain("if (amoBlocked) {");
  });

  it("classifies the failure instead of presenting every error as a refusal", () => {
    expect(catchBlock).toContain("setAmoQueueError(amoQueueErrorMessage(e));");
    expect(catchBlock).not.toContain("paperErrorMessage(e)");
  });

  it("still routes an expired session to the session-expiry flow first", () => {
    expect(catchBlock).toContain("if (isAuthError(e)) {");
    expect(catchBlock).toContain("setSessionExpired(true);");
    expect(catchBlock.indexOf("isAuthError(e)")).toBeLessThan(
      catchBlock.indexOf("amoQueueErrorMessage(e)")
    );
  });

  it("does not clear the key on failure; only success/replay reset it", () => {
    expect(catchBlock).not.toContain("amoClientOrderIdRef.current = null");
    // The key is resolved ONCE from the built request and sent with it, so a
    // transport retry of the same ticket cannot mint a different id.
    expect(queueAmo).toContain(
      "const amoKey = amoIdempotencyKey(amoClientOrderIdRef.current, buildAmoRequest(amoArgs));"
    );
    expect(queueAmo).toContain("amoIdempotencyKey(amoClientOrderIdRef.current");
    const afterCatch = queueAmo.slice(queueAmo.indexOf("// A replayed client order id"));
    // Exactly the replayed-AMO branch and the successful-queue path drop the key.
    expect(afterCatch.split("amoClientOrderIdRef.current = null").length - 1).toBe(2);
  });
});

// A successful HTTP response with a missing/unknown status establishes neither
// a fresh queue nor a replay. It must not announce success, and it must not
// drop the idempotency key or the ticket, or the same-ticket retry would mint a
// duplicate instead of replaying the original id.
describe("an unconfirmed queue response keeps the ticket and its idempotency key", () => {
  const queueAmo = region("const queueAmo = async () => {", "// Cancel is only offered for QUEUED");
  const unconfirmed = region(
    'if (queueOutcome.outcome === "unconfirmed") {',
    "AMO queued in StrikeNova"
  );

  it("shows the unconfirmed notice on the same channel as a queued AMO", () => {
    expect(unconfirmed).toContain("setAmoNotice(queueOutcome.notice);");
    expect(unconfirmed).toContain('setBuilderTab("amo");');
    expect(unconfirmed).toContain("await loadAmoOrders();");
    // The list refresh is evidence, never a success announcement.
    expect(unconfirmed).not.toContain("AMO queued in StrikeNova");
  });

  it("never drops the key, the ticket or the seeded limits", () => {
    expect(unconfirmed).not.toContain("amoClientOrderIdRef.current");
    expect(unconfirmed).not.toContain("resetBuilderState");
    expect(unconfirmed).not.toContain("amoLimitIdentitiesRef");
    expect(unconfirmed).not.toContain("commitAmoLimitPrices");
    expect(unconfirmed).not.toContain("setOrderTiming");
  });

  it("resolves the idempotency key once, so a retry reuses the same id", () => {
    expect(queueAmo.split("amoIdempotencyKey(").length - 1).toBe(1);
    expect(queueAmo).toContain("amoClientOrderIdRef.current = amoKey;");
    expect(queueAmo).toContain("clientOrderId: amoKey.id");
  });
});

// Medium-severity finding: the confirm-time `invalidated` branch duplicated the
// invalidation effect's cleanup but dropped `setOrderTiming("regular")` and the
// frozen limit-price reset. After a confirm-time invalidation the selector kept
// reading "AMO" with stale seeded prices until the effect happened to run on
// the same status change — two divergent cleanups for one event. All seven
// steps now live in `invalidateAmoReview`, and both paths call only it.
describe("both AMO-review invalidation paths run one complete cleanup", () => {
  const helper = region(
    "const invalidateAmoReview = useCallback(() => {",
    "// Issue #160 (review intent)"
  );
  const effect = region(
    'if (!reviewOpen || reviewTiming !== "amo") return;',
    "// Issue #160: keep the frozen LIMIT prices tied"
  );
  const executeReviewed = region(
    "const executeReviewed = () => {",
    "// Phase 6.9: V2 execution path"
  );

  const STEPS = [
    "setReviewOpen(false);",
    "setReviewTiming(null);",
    'setOrderTiming("regular");',
    "setAmoQueueError(null);",
    "amoLimitIdentitiesRef.current = {};",
    "commitAmoLimitPrices({});",
    "setAmoNotice(AMO_REVIEW_INVALIDATED_MSG);",
  ];

  it("performs every step of the invalidation cleanup", () => {
    for (const step of STEPS) {
      expect(helper, `invalidateAmoReview does not run ${step}`).toContain(step);
    }
  });

  it("is the invalidation effect's only cleanup", () => {
    expect(effect).toContain("invalidateAmoReview();");
    for (const step of STEPS) {
      expect(effect, `the effect inlines ${step}`).not.toContain(step);
    }
  });

  it("is called from the confirm-time invalidated branch, not re-implemented", () => {
    expect(executeReviewed).toContain('if (action === "invalidated") {');
    const branchStart = executeReviewed.indexOf('if (action === "invalidated") {');
    const branchEnd = executeReviewed.indexOf("return;", branchStart);
    expect(branchEnd).toBeGreaterThan(branchStart);
    const branch = executeReviewed.slice(branchStart, branchEnd);
    expect(branch).toContain("invalidateAmoReview();");
    for (const step of STEPS) {
      expect(branch, `the invalidated branch inlines ${step}`).not.toContain(step);
    }
  });

  it("closes the review before any dispatch, so nothing falls through", () => {
    // The helper closes the panel and the branch returns; an invalidated AMO
    // review can never reach `queueAmo` or `confirmExecute`.
    expect(executeReviewed.indexOf("invalidateAmoReview();")).toBeLessThan(
      executeReviewed.indexOf("dispatchReviewedConfirm(")
    );
  });

  it("keeps the server-authoritative status check in both paths", () => {
    const resolution = "resolveReviewedExecution({ reviewTiming, marketStatus, marketStatusError })";
    expect(effect).toContain(resolution);
    expect(executeReviewed).toContain(resolution);
    // The confirm path still dispatches from the frozen intent, never the
    // mutable selector.
    expect(executeReviewed).not.toContain("orderTiming");
  });

  it("resets only the review/timing/limit state, not the ticket", () => {
    for (const untouched of [
      "setLegs(",
      "setStrategyName(",
      "setDynamicTemplateId(",
      "amoClientOrderIdRef.current = null",
      "setBuilderTab(",
    ]) {
      expect(helper, `invalidateAmoReview resets ${untouched}`).not.toContain(untouched);
    }
  });
});

describe("a stale queue error never survives a fresh review", () => {
  const openReview = region("const openReview = () => {", "const cancelReview");
  const gate = region(
    'if (orderTiming === "amo" && !amoMarketVerifiedClosed(',
    "setShowAddLeg(false);"
  );

  it("clears the previous queue error only after every gate passed", () => {
    expect(openReview).toContain("setAmoQueueError(null);");
    const clear = openReview.indexOf("setAmoQueueError(null);");
    const lastGate = openReview.indexOf("amoMarketVerifiedClosed(");
    expect(lastGate).toBeGreaterThan(-1);
    expect(openReview.indexOf("if (!validation.valid) return;")).toBeLessThan(clear);
    expect(lastGate).toBeLessThan(clear);
    // ... and the review is still frozen/opened from that same clean state.
    expect(clear).toBeLessThan(openReview.indexOf("setReviewTiming("));
    expect(clear).toBeLessThan(openReview.indexOf("setReviewOpen(true);"));
  });

  it("keeps the refusal's own message when the open itself fails", () => {
    // The gate writes its explanation and returns BEFORE the clear, so a
    // refused open (unverifiable market state) never wipes its own error.
    expect(gate).toContain("setAmoQueueError(");
    expect(gate).not.toContain("setAmoQueueError(null)");
    expect(gate).toContain("return;");
    const refusedReturn = openReview.indexOf("return;", openReview.indexOf("amoMarketVerifiedClosed("));
    expect(refusedReturn).toBeGreaterThan(-1);
    expect(refusedReturn).toBeLessThan(openReview.indexOf("setAmoQueueError(null);"));
  });
});
