import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";

// A successful AMO queue used to carry its own partial copy of the builder
// reset, which omitted the dynamic-template state: `dynamicTemplateId`,
// `dynamicResolution`, `dynamicResolutionSnapshot` and `dynamicResolutionError`
// survived the reset, so the next ticket could resolve a stale template. The
// suite has no DOM harness (this page is a client component that fetches on
// mount), so the regression is pinned at the source level: the success path
// calls the ONE canonical reset, that reset clears the dynamic-template state
// as well as the builder state, and the AMO-specific cleanup is still there.
const source = readFileSync(new URL("./page.js", import.meta.url), "utf8");

function region(startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  expect(start, `missing ${startMarker}`).toBeGreaterThan(-1);
  const end = source.indexOf(endMarker, start);
  expect(end, `missing ${endMarker}`).toBeGreaterThan(start);
  return source.slice(start, end);
}

describe("AMO queue success reset", () => {
  const queueAmo = region("const queueAmo = async () => {", "// Cancel is only offered for QUEUED");
  const reset = region("const resetBuilderState = () => {", "const closePosition = async");

  it("resets the builder through the canonical reset, not a second copy", () => {
    expect(queueAmo).toContain("resetBuilderState();");
    // No second, partial reset: the duplicated block re-listed the setters and
    // is exactly how the dynamic-template fields came to be left behind.
    expect(queueAmo).not.toContain("setLegs([])");
    expect(queueAmo).not.toContain("setDynamicTemplateId(");
    expect(queueAmo).not.toContain("setDynamicResolution(");
  });

  it("clears the dynamic-template state and the normal builder state", () => {
    for (const setter of [
      "setLegs([])",
      "setStrategyName(null)",
      "setStrategyId(",
      "setStrategyCreatedAt(",
      'setStrategySource("custom")',
      "setReviewOpen(false)",
      "setReviewTiming(null)",
      "setShift(0)",
      "setWidth(0)",
      "setHedge(0)",
      "setShowAddLeg(false)",
      "setDynamicTemplateId(null)",
      "setDynamicResolution(null)",
      "setDynamicResolutionSnapshot(null)",
      "setDynamicResolutionError(null)",
    ]) {
      expect(reset, `resetBuilderState does not call ${setter}`).toContain(setter);
    }
  });

  it("keeps the AMO-specific cleanup and the queue refresh after the reset", () => {
    // The notice is the AMO channel the tab it navigates to renders.
    expect(queueAmo).toContain("setAmoNotice(");
    expect(queueAmo).toContain('setOrderTiming("regular")');
    expect(queueAmo).toContain("amoLimitIdentitiesRef.current = {}");
    expect(queueAmo).toContain("commitAmoLimitPrices({})");
    expect(queueAmo).toContain("amoClientOrderIdRef.current = null");
    expect(queueAmo).toContain('setBuilderTab("amo")');
    expect(queueAmo).toContain("await loadAmoOrders()");
    expect(queueAmo).toContain("setAmoQueueError(null)");
    expect(queueAmo).toContain("setAmoCancelError(null)");
  });

  it("does not fetch the queue on the general logged-in mount", () => {
    // The queue is only rendered on the Scheduled AMO tab; the tab effect and
    // the explicit post-queue/cancel refreshes own the fetch, so a user who
    // never opens that tab sends no initial request.
    const mount = region("useEffect(() => {\n    if (!loggedIn) return;", "// Opening the Scheduled AMO tab re-reads the queue");
    expect(mount).toContain("loadPortfolio()");
    expect(mount).toContain("loadJournal()");
    expect(mount).toContain("loadBrokerProfile()");
    expect(mount).not.toContain("loadAmoOrders()");
    expect(source).toContain('if (loggedIn && builderTab === "amo") loadAmoOrders();');
  });
});
