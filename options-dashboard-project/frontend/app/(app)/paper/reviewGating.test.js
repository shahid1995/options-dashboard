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
    expect(executeReviewed).toContain("setAmoNotice(AMO_REVIEW_INVALIDATED_MSG);");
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
    expect(button).toContain("disabled={!canExecute || !gateOpen}");
    expect(button).toContain('"Queue Paper AMO"');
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
