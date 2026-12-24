import { describe, it, expect, beforeEach } from "vitest";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import {
  acknowledgementErrorCode,
  buildConsentSnapshot,
  canReassess,
  consentSnapshotsEqual,
  isExecutionInFlight,
  isManualAcknowledgementRequired,
  resetExecutionLockForTests,
  withExecutionLock,
  MANUAL_ACK_CODE,
  REASSESS_RETRY_LIMIT,
} from "@/lib/paperExecutionGuard";

const here = dirname(fileURLToPath(import.meta.url));
const paperSource = readFileSync(join(here, "page.js"), "utf8");
const positionsSource = readFileSync(join(here, "..", "positions", "page.js"), "utf8");

function block(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  expect(start, `missing start marker: ${startMarker}`).toBeGreaterThanOrEqual(0);
  const end = source.indexOf(endMarker, start + startMarker.length);
  expect(end, `missing end marker: ${endMarker}`).toBeGreaterThan(start);
  return source.slice(start, end);
}

const executeTradeAllBlock = block(
  paperSource,
  "  const executeTradeAll = async () => {",
  "  // ---- Review-before-execution (Phase 1) ----"
);
const runPreviewFlowBlock = block(
  paperSource,
  "  const runPreviewFlow = async () => {",
  "  const doExecuteV2 = async (preview, confirmed) => {"
);
const doExecuteV2Block = block(
  paperSource,
  "  const doExecuteV2 = async (preview, confirmed) => {",
  "  // Confirm a changed V2 preview."
);
const confirmExecuteV2Block = block(
  paperSource,
  "  const confirmExecuteV2 = async () => {",
  "  // Phase 6.10: retry failed V2 execution"
);
const retryExecuteV2Block = block(
  paperSource,
  "  const retryExecuteV2 = async () => {",
  "  const confirmExecute = async () => {"
);
const confirmExecuteBlock = block(
  paperSource,
  "  const confirmExecute = async () => {",
  "  const resetBuilderState = () => {"
);
const closePositionBlock = block(
  paperSource,
  "  const closePosition = async (id, qty) => {",
  "  // ---- Phase 5.2: bulk exit"
);
const confirmBulkExitBlock = block(
  paperSource,
  "  const confirmBulkExit = async () => {",
  "  const resetPaperPortfolio = async () => {"
);

const exitFlowStart = positionsSource.indexOf("export function ExitFlow(");
const exitFlowEnd = positionsSource.indexOf("\nexport function PositionRow", exitFlowStart);
const exitFlowSource =
  exitFlowStart >= 0 && exitFlowEnd > exitFlowStart
    ? positionsSource.slice(exitFlowStart, exitFlowEnd)
    : "";
const exitPreviewBlock = block(
  exitFlowSource,
  "  const handlePreview = async () => {",
  "  const handleConfirm = async () => {"
);
const exitConfirmBlock = block(
  exitFlowSource,
  "  const handleConfirm = async () => {",
  "  const badge = (text, color, bg) => ("
);

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function validAssessment(overrides = {}) {
  return {
    origin: "manual",
    candidate_id: "candidate-1",
    candidate_backed: true,
    opportunity_available: true,
    day32_status: "OK",
    day33_status: "OK",
    risk_status: "MISSING",
    warnings: ["manual: paper trade warning"],
    acknowledgement_required: true,
    assessment_token: "assess-token-1",
    acknowledgement_token: null,
    ...overrides,
  };
}

beforeEach(() => {
  resetExecutionLockForTests();
});

// ---------------------------------------------------------------------------
// Behavioural tests: application-wide synchronous execution lock
// ---------------------------------------------------------------------------

describe("application-wide shared execution lock (behavioural)", () => {
  it("is acquired synchronously and rejects a second invocation before another request starts", async () => {
    const gate = deferred();
    let taskCalls = 0;
    const first = withExecutionLock(() => {
      taskCalls += 1;
      return gate.promise;
    });
    // No await occurred yet: the lock must already be held.
    expect(isExecutionInFlight()).toBe(true);
    const second = await withExecutionLock(async () => {
      taskCalls += 1;
      return "duplicate";
    });
    expect(second).toEqual({ started: false });
    expect(taskCalls).toBe(1);
    gate.resolve("done");
    await expect(first).resolves.toEqual({ started: true, value: "done" });
    expect(isExecutionInFlight()).toBe(false);
  });

  it("prevents a custom execution and a Positions ExitFlow confirmation from running concurrently", async () => {
    const gate = deferred();
    let exitSubmissions = 0;
    const customExecution = () => withExecutionLock(() => gate.promise);
    const exitFlowConfirm = () =>
      withExecutionLock(async () => {
        exitSubmissions += 1;
        return "confirmed";
      });

    const first = customExecution();
    const second = await exitFlowConfirm();
    expect(second.started).toBe(false);
    expect(exitSubmissions).toBe(0);
    gate.resolve("custom done");
    await first;
    expect(isExecutionInFlight()).toBe(false);
  });

  it("makes two rapid Positions confirmation calls result in one submission", async () => {
    const gate = deferred();
    let submissions = 0;
    const rapidConfirm = () =>
      withExecutionLock(() => {
        submissions += 1;
        return gate.promise;
      });

    const first = rapidConfirm();
    const second = await rapidConfirm();
    expect(second.started).toBe(false);
    expect(submissions).toBe(1);
    gate.resolve();
    await first;
    expect(isExecutionInFlight()).toBe(false);
  });

  it("prevents an individual close and account-wide Exit All from racing", async () => {
    const gate = deferred();
    let bulkCalls = 0;
    const individualClose = () => withExecutionLock(() => gate.promise);
    const exitAll = () =>
      withExecutionLock(async () => {
        bulkCalls += 1;
      });

    const first = individualClose();
    const second = await exitAll();
    expect(second.started).toBe(false);
    expect(bulkCalls).toBe(0);
    gate.resolve();
    await first;
  });

  it("releases the lock after resolve, reject, synchronous throw and early return", async () => {
    await expect(withExecutionLock(async () => "ok")).resolves.toEqual({
      started: true,
      value: "ok",
    });
    expect(isExecutionInFlight()).toBe(false);

    await expect(
      withExecutionLock(async () => {
        throw new Error("terminal failure");
      })
    ).rejects.toThrow("terminal failure");
    expect(isExecutionInFlight()).toBe(false);

    await expect(
      withExecutionLock(() => {
        throw new Error("sync failure");
      })
    ).rejects.toThrow("sync failure");
    expect(isExecutionInFlight()).toBe(false);

    await withExecutionLock(async () => {
      const accepted = false;
      if (!accepted) return;
    });
    expect(isExecutionInFlight()).toBe(false);
  });

  it("does not hold the lock while a human reviews a preview or confirmation", async () => {
    const previewGate = deferred();
    const previewFlow = () =>
      withExecutionLock(async () => {
        const previewResponse = await previewGate.promise;
        return previewResponse.status;
      });

    const flow = previewFlow();
    expect(isExecutionInFlight()).toBe(true);
    previewGate.resolve({ status: "PREVIEW" });
    await expect(flow).resolves.toEqual({ started: true, value: "PREVIEW" });
    // Human review time: preview finished, confirmation not yet clicked.
    expect(isExecutionInFlight()).toBe(false);

    const confirmGate = deferred();
    const confirm = withExecutionLock(() => confirmGate.promise);
    expect(isExecutionInFlight()).toBe(true);
    confirmGate.resolve("confirmed");
    await confirm;
    expect(isExecutionInFlight()).toBe(false);
  });

  it("keeps the lock across automatic retry and refuses recursive acquisition", async () => {
    let gateFreePreviewCalls = 0;
    let nestedResult = null;
    await withExecutionLock(async () => {
      // Gate-free internal preview runs while the caller's lock is held.
      expect(isExecutionInFlight()).toBe(true);
      gateFreePreviewCalls += 1;
      // A nested acquisition attempt (e.g. retry re-entering a gated handler) is refused.
      nestedResult = await withExecutionLock(async () => "should not run");
      expect(isExecutionInFlight()).toBe(true);
    });
    expect(nestedResult).toEqual({ started: false });
    expect(gateFreePreviewCalls).toBe(1);
    expect(isExecutionInFlight()).toBe(false);
  });

  it("allows a new independent attempt after a prior terminal failure", async () => {
    const failed = await withExecutionLock(async () => {
      throw new Error("first attempt failed");
    }).catch((e) => e);
    expect(failed).toBeInstanceOf(Error);
    expect(isExecutionInFlight()).toBe(false);

    const next = await withExecutionLock(async () => "new attempt");
    expect(next).toEqual({ started: true, value: "new attempt" });
    expect(isExecutionInFlight()).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// Behavioural tests: complete manual consent snapshot
// ---------------------------------------------------------------------------

describe("manual consent snapshot (behavioural)", () => {
  it("ignores fresh token fields and is stable for the same consent context", () => {
    const first = buildConsentSnapshot(validAssessment());
    const second = buildConsentSnapshot(
      validAssessment({
        assessment_token: "assess-token-2",
        acknowledgement_token: "ack-token-1",
      })
    );
    expect(first).not.toBeNull();
    expect(consentSnapshotsEqual(first, second)).toBe(true);
  });

  it.each([
    ["origin", { origin: "template" }],
    ["candidate identity", { candidate_id: "candidate-2" }],
    ["candidate identity becoming null", { candidate_id: null }],
    ["candidate_backed", { candidate_backed: false }],
    ["opportunity_available", { opportunity_available: false }],
    ["Day-32 status", { day32_status: "UNAVAILABLE" }],
    ["Day-33 status", { day33_status: "UNAVAILABLE" }],
    ["risk_status", { risk_status: "APPROVED" }],
    ["warnings content", { warnings: ["manual: different warning"] }],
    ["warnings order", { warnings: ["b", "a"] }],
    ["acknowledgement_required", { acknowledgement_required: false }],
    ["an additional consent field", { extra_consent_flag: true }],
  ])("detects a change in %s", (_label, override) => {
    const before = buildConsentSnapshot(validAssessment());
    const after = buildConsentSnapshot(validAssessment(override));
    expect(after).not.toBeNull();
    expect(consentSnapshotsEqual(before, after)).toBe(false);
  });

  it("is independent of object key insertion order", () => {
    const a = validAssessment();
    const b = {};
    for (const key of Object.keys(a).reverse()) b[key] = a[key];
    expect(consentSnapshotsEqual(buildConsentSnapshot(a), buildConsentSnapshot(b))).toBe(true);
  });

  it("is stable for mixed-case and nested keys inserted in different orders", () => {
    const first = validAssessment({
      ZetaFlag: true,
      alpha_flag: "a",
      NestedExtra: { zKey: 1, AKey: 2, mKey: { zz: "z", AA: "a" } },
    });
    const second = {};
    for (const key of Object.keys(first).reverse()) second[key] = first[key];
    second.NestedExtra = {
      mKey: { AA: "a", zz: "z" },
      AKey: 2,
      zKey: 1,
    };
    const firstSnapshot = buildConsentSnapshot(first);
    const secondSnapshot = buildConsentSnapshot(second);
    expect(firstSnapshot).not.toBeNull();
    expect(consentSnapshotsEqual(firstSnapshot, secondSnapshot)).toBe(true);
    expect(JSON.parse(firstSnapshot).ZetaFlag).toBe(true);
    expect(JSON.parse(firstSnapshot).NestedExtra).toEqual({
      AKey: 2,
      mKey: { AA: "a", zz: "z" },
      zKey: 1,
    });
    // A changed mixed-case field participates in consent comparison.
    const changed = validAssessment({
      ZetaFlag: false,
      alpha_flag: "a",
      NestedExtra: { zKey: 1, AKey: 2, mKey: { zz: "z", AA: "a" } },
    });
    expect(consentSnapshotsEqual(firstSnapshot, buildConsentSnapshot(changed))).toBe(false);
  });

  it("fails closed when required consent fields are missing", () => {
    const required = [
      "origin",
      "candidate_id",
      "candidate_backed",
      "opportunity_available",
      "day32_status",
      "day33_status",
      "risk_status",
      "warnings",
      "acknowledgement_required",
      "assessment_token",
    ];
    for (const field of required) {
      const assessment = validAssessment();
      delete assessment[field];
      expect(buildConsentSnapshot(assessment), `missing ${field}`).toBeNull();
    }
    expect(consentSnapshotsEqual(null, null)).toBe(false);
    expect(consentSnapshotsEqual(buildConsentSnapshot(validAssessment()), null)).toBe(false);
  });

  it("fails closed when consent fields are malformed", () => {
    expect(buildConsentSnapshot(null)).toBeNull();
    expect(buildConsentSnapshot([])).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ origin: "" }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ candidate_id: "" }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ candidate_id: 1 }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ candidate_backed: "true" }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ opportunity_available: null }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ day32_status: "" }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ day33_status: null }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ risk_status: "" }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ warnings: "not-a-list" }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ warnings: [1] }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ acknowledgement_required: "yes" }))).toBeNull();
    expect(buildConsentSnapshot(validAssessment({ assessment_token: "" }))).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Behavioural tests: acknowledgement error matching and retry bounds
// ---------------------------------------------------------------------------

describe("acknowledgement retry helpers (behavioural)", () => {
  it("matches only the exact MANUAL_ACKNOWLEDGEMENT_REQUIRED code", () => {
    expect(
      acknowledgementErrorCode({
        response: { data: { detail: `${MANUAL_ACK_CODE}: Paper order was not executed.` } },
      })
    ).toBe(MANUAL_ACK_CODE);
    expect(
      acknowledgementErrorCode({ message: "MANUAL_ACKNOWLEDGEMENT_REQUIRED: retry" })
    ).toBe(MANUAL_ACK_CODE);
    expect(isManualAcknowledgementRequired({ message: "MANUAL_ACKNOWLEDGEMENT_REQUIRED: x" })).toBe(true);
  });

  it("does not trigger acknowledgement retry for unrelated errors or near-miss codes", () => {
    expect(
      acknowledgementErrorCode({ response: { data: { detail: "RISK_ACKNOWLEDGEMENT_REQUIRED: x" } } })
    ).toBe("RISK_ACKNOWLEDGEMENT_REQUIRED");
    expect(isManualAcknowledgementRequired({ message: "RISK_ACKNOWLEDGEMENT_REQUIRED: x" })).toBe(false);
    expect(isManualAcknowledgementRequired({ message: "MANUAL_ACKNOWLEDGEMENT_REQUIRED_EXTRA: x" })).toBe(false);
    expect(isManualAcknowledgementRequired({ message: "Something else" })).toBe(false);
    expect(isManualAcknowledgementRequired({ response: { data: { detail: { code: "x" } } } })).toBe(false);
  });

  it("bounds reassessment to the exact code and retry limit", () => {
    expect(canReassess(MANUAL_ACK_CODE, 0)).toBe(true);
    expect(canReassess(MANUAL_ACK_CODE, 1)).toBe(true);
    expect(canReassess(MANUAL_ACK_CODE, REASSESS_RETRY_LIMIT)).toBe(false);
    expect(canReassess(MANUAL_ACK_CODE, REASSESS_RETRY_LIMIT + 1)).toBe(false);
    expect(canReassess("RISK_ACKNOWLEDGEMENT_REQUIRED", 0)).toBe(false);
    expect(canReassess("", 0)).toBe(false);
  });

  it("releases lock and counter state on retry exhaustion and cancellation", async () => {
    let attempts = 0;
    let retries = 0;
    await withExecutionLock(async () => {
      for (let attempt = 0; attempt < 3; attempt++) {
        attempts += 1;
        if (!canReassess(MANUAL_ACK_CODE, retries)) break;
        retries += 1;
      }
    });
    expect(attempts).toBe(REASSESS_RETRY_LIMIT + 1);
    expect(retries).toBe(REASSESS_RETRY_LIMIT);
    expect(isExecutionInFlight()).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// Source assertions: runtime wiring of the shared lock and consent flow.
// These read source text; they do not execute React handlers in a browser.
// ---------------------------------------------------------------------------

describe("source assertions: application-wide execution entry-point wiring", () => {
  it("locates the Positions ExitFlow source block", () => {
    expect(exitFlowStart).toBeGreaterThanOrEqual(0);
    expect(exitFlowEnd).toBeGreaterThan(exitFlowStart);
  });

  it("paper page uses the shared hook/helper and has no per-page execution refs", () => {
    expect(paperSource).toContain("useExecutionInFlight()");
    expect(paperSource).toContain("withExecutionLock(async () => {");
    expect(paperSource).not.toContain("orderInFlightRef");
    expect(paperSource).not.toContain("bulkInFlightRef");
    expect(paperSource).not.toContain("setOrderInFlight");
    expect(paperSource).not.toContain("setBulkBusy");
    expect(paperSource).not.toContain("setLoading(");
  });

  it("every paper execution and exit handler runs under the shared lock", () => {
    expect(executeTradeAllBlock).toContain("withExecutionLock(async () => {");
    expect(confirmExecuteV2Block).toContain("withExecutionLock(async () => {");
    expect(confirmExecuteV2Block).toContain("await doExecuteV2(preview, confirmed)");
    expect(confirmExecuteV2Block).toContain("buildPreviewConfirmation(preview.legs)");
    expect(retryExecuteV2Block).toContain("withExecutionLock(async () => {");
    expect(retryExecuteV2Block).toContain("await doExecuteV2(preview, confirmed)");
    expect(confirmExecuteBlock).toContain("withExecutionLock(async () => {");
    expect(confirmExecuteBlock).toContain("await runPreviewFlow()");
    expect(confirmExecuteBlock).toContain("await executeTradeAll()");
    expect(closePositionBlock).toContain("withExecutionLock(async () => {");
    expect(closePositionBlock).toContain("await exitPaperPosition(");
    expect(confirmBulkExitBlock).toContain("withExecutionLock(async () => {");
  });

  it("gated UI handlers check the shared synchronous state before opening", () => {
    expect(paperSource).toMatch(/const openReview = \(\) => \{\s*if \(legs\.length === 0 \|\| isExecutionInFlight\(\)\) return;/);
    expect(paperSource).toMatch(/const openExitAll = \(\) => \{\s*if \(isExecutionInFlight\(\)\) return;/);
    expect(paperSource).toMatch(/const cancelBulkExit = \(\) => \{\s*if \(isExecutionInFlight\(\)\) return;/);
    expect(paperSource).toMatch(/if \(!templateId \|\| isExecutionInFlight\(\)\) return;/);
    expect(paperSource).toMatch(/const confirmBulkExit = async \(\) => \{\s*const modal = bulkExitModal;\s*if \(!modal \|\| isExecutionInFlight\(\)\) return;/);
  });

  it("Positions ExitFlow preview and confirm both use the shared lock and busy state", () => {
    expect(exitFlowSource).toContain("const loading = useExecutionInFlight();");
    expect(exitFlowSource).not.toContain("setLoading(");
    expect(exitPreviewBlock).toContain("withExecutionLock(async () => {");
    expect(exitPreviewBlock).toContain("await previewExitIntent(payload)");
    expect(exitConfirmBlock).toContain("withExecutionLock(async () => {");
    expect(exitConfirmBlock).toContain("await confirmExitIntent(payload)");
    expect(exitConfirmBlock).toContain("client_order_id: clientOrderId");
    expect(exitConfirmBlock).not.toMatch(/client_order_id:\s*`(exit-\$\{Date\.now)/);
    // Lock is released when the preview response returns, before human confirmation.
    expect(exitPreviewBlock.indexOf("await previewExitIntent(payload)")).toBeLessThan(
      exitPreviewBlock.lastIndexOf("});")
    );
  });

  it("ExitFlow busy state is reflected in the confirm/preview controls", () => {
    expect(exitFlowSource).toContain("loading");
    expect(exitFlowSource).toMatch(/disabled=\{[^}]*loading[^}]*\}/);
  });
});

describe("source assertions: bulk exit and all-or-nothing wiring", () => {
  it("account-wide Exit All calls the single bulk backend endpoint under lock", () => {
    expect(confirmBulkExitBlock).toContain("await exitAllPaperPositions(request)");
    expect(confirmBulkExitBlock).toContain("await exitPaperStrategy(modal.target.executionId, request)");
    // No frontend loop that could execute an eligible subset after a partial failure.
    expect(confirmBulkExitBlock).not.toContain("exitPaperPosition(");
    expect(confirmBulkExitBlock).not.toContain("closePosition(");
    expect(confirmBulkExitBlock).not.toContain("for (");
  });
});

describe("source assertions: V2 preview, confirmation and retry lock lifecycle", () => {
  it("routes the dialog Confirm & Execute button through the locked handler", () => {
    expect(paperSource).toMatch(/onClick=\{confirmExecuteV2\}[\s\S]{0,400}Confirm & Execute/);
    expect(paperSource).not.toMatch(/doExecuteV2\(executePreviewResult/);
  });

  it("keeps runPreviewFlow and doExecuteV2 gate-free so automatic retry retains the lock without recursion", () => {
    expect(runPreviewFlowBlock).not.toContain("withExecutionLock");
    expect(runPreviewFlowBlock).not.toContain("isExecutionInFlight");
    expect(doExecuteV2Block).not.toContain("withExecutionLock");
    expect(doExecuteV2Block).not.toContain("isExecutionInFlight");
    expect(doExecuteV2Block).toContain("const outcome = await runPreviewFlow()");
  });

  it("requires fresh dialogue confirmation when the refreshed V2 preview changed", () => {
    expect(runPreviewFlowBlock).toContain('if (preview.status === "UNCHANGED")');
    expect(runPreviewFlowBlock).toContain("await doExecuteV2(preview, previewConfirmation)");
    expect(runPreviewFlowBlock).toContain("setExecutePreviewResult(preview)");
    expect(runPreviewFlowBlock).toContain("setExecuteConfirmOpen(true)");
    expect(runPreviewFlowBlock).toContain('return "confirm"');
    expect(confirmExecuteV2Block).toContain("buildPreviewConfirmation(preview.legs)");
    expect(doExecuteV2Block).toContain("setExecuteConfirmOpen(false)");
    expect(doExecuteV2Block).toContain("setExecutePreviewResult(null)");
  });

  it("retries only the exact acknowledgement code and resets counter state on terminal paths", () => {
    expect(doExecuteV2Block).toContain("acknowledgementErrorCode(e)");
    expect(doExecuteV2Block).toContain("canReassess(code, reassessAttemptsRef.current)");
    expect(doExecuteV2Block).toContain("reassessAttemptsRef.current += 1");
    expect(doExecuteV2Block).toMatch(/if \(outcome === "failed" \|\| outcome === "auth" \|\| outcome === "noop"\)/);
    expect(doExecuteV2Block).toContain("reassessAttemptsRef.current = 0");
    expect(doExecuteV2Block).toContain("setLastFailedExecution({ preview, confirmed, clientOrderId })");
  });

  it("resets retry counter on explicit dialog cancel and retry-banner dismiss without submitting", () => {
    expect(paperSource).toMatch(
      /setExecuteConfirmOpen\(false\); setExecutePreviewResult\(null\); reassessAttemptsRef\.current = 0;/
    );
    expect(paperSource).toMatch(/setLastFailedExecution\(null\); reassessAttemptsRef\.current = 0;/);
    const cancelMatch = paperSource.match(
      /onClick=\{\(\) => \{ setExecuteConfirmOpen\(false\); setExecutePreviewResult\(null\); reassessAttemptsRef\.current = 0; \}\}/
    );
    expect(cancelMatch).not.toBeNull();
    expect(cancelMatch[0]).not.toContain("doExecuteV2");
    expect(cancelMatch[0]).not.toContain("executeTemplate");
    expect(cancelMatch[0]).not.toContain("submitPaperExecution");
  });
});

describe("source assertions: manual consent snapshot and risk_status wiring", () => {
  it("uses the complete consent snapshot on initial assessment and retry", () => {
    expect(executeTradeAllBlock).toContain("const consentSnapshot = buildConsentSnapshot(assessment)");
    expect(executeTradeAllBlock).toContain("if (!consentSnapshot)");
    expect(executeTradeAllBlock).toContain("const nextSnapshot = buildConsentSnapshot(a2)");
    expect(executeTradeAllBlock).toContain("if (!nextSnapshot)");
    expect(executeTradeAllBlock).toContain("consentSnapshotsEqual(consentSnapshot, nextSnapshot)");
    expect(executeTradeAllBlock).not.toContain("warningsEqual");
    expect(executeTradeAllBlock).not.toMatch(/risk_status\s*[:=]/);
    expect((executeTradeAllBlock.match(/window\.confirm\(/g) || []).length).toBeGreaterThanOrEqual(2);
  });

  it("fails closed in V2 before acknowledgement when consent context is unverifiable", () => {
    expect(doExecuteV2Block).toContain("if (!buildConsentSnapshot(assessment))");
    expect(doExecuteV2Block).toContain("reassessAttemptsRef.current = 0");
  });

  it("manual path preserves assess -> confirm -> acknowledge -> submit across the same request", () => {
    const assessAt = executeTradeAllBlock.indexOf("await assessPaperExecution(order)");
    const confirmAt = executeTradeAllBlock.indexOf("window.confirm(");
    const ackAt = executeTradeAllBlock.indexOf("await acknowledgePaperExecution(assessmentToken, order)");
    const submitAt = executeTradeAllBlock.indexOf("await submitPaperExecution(execOrder)");
    expect(assessAt).toBeGreaterThan(-1);
    expect(confirmAt).toBeGreaterThan(assessAt);
    expect(ackAt).toBeGreaterThan(confirmAt);
    expect(submitAt).toBeGreaterThan(ackAt);
    // Retry keeps the same `order` and only swaps the fresh acknowledgement token.
    expect(executeTradeAllBlock).toContain("await assessPaperExecution(order)");
    expect(executeTradeAllBlock).toContain("await acknowledgePaperExecution(a2?.assessment_token, order)");
    expect(executeTradeAllBlock).toContain("execOrder = { ...order, acknowledgement_token: tok2 }");
  });

  it("reuses a stable clientOrderId within one logical attempt and generates a new one per new attempt", () => {
    expect(confirmExecuteBlock).toContain("currentClientOrderIdRef.current = `exec-${dynamicTemplateId}-${Date.now()}-");
    expect(retryExecuteV2Block).toContain("currentClientOrderIdRef.current = clientOrderId");
    expect(retryExecuteV2Block).not.toContain("Date.now()");
    expect(confirmExecuteV2Block).not.toContain("Date.now()");
    expect(exitFlowSource).toContain("const [clientOrderId] = useState(");
  });
});
