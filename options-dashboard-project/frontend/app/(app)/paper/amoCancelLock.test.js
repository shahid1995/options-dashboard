import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";

// `cancelAmo` used to guard on the `amoCancelInFlight` React state. The state
// setter is not a synchronous mutex: a second click — on the same AMO card or
// on a DIFFERENT queued card — reaches the handler before the first
// `setAmoCancelInFlight` re-renders, reads the same stale value and issues a
// second cancel request. The backend CAS rejects that second request (409), so
// the user sees a "Cancel" error banner for an order the first request did in
// fact cancel. The guard is now a ref, mirroring `orderInFlightRef`.
//
// The page has no DOM harness (a client component that fetches on mount), so —
// as in `amoReset.test.js` and `reviewGating.test.js` — the wiring is pinned at
// the source level: the ref is checked synchronously before the dialog, it is
// acquired only after confirmation and before the first await, and it is
// released in `finally` together with the render indicator.
const source = readFileSync(new URL("./page.js", import.meta.url), "utf8");

function region(startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  expect(start, `missing ${startMarker}`).toBeGreaterThan(-1);
  const end = source.indexOf(endMarker, start);
  expect(end, `missing ${endMarker}`).toBeGreaterThan(start);
  return source.slice(start, end);
}

describe("cancelAmo in-flight guard is a synchronous ref", () => {
  const cancelAmo = region(
    "const cancelAmo = async (amoId) => {",
    "// ---- Review-before-execution (Phase 1) ----"
  );
  const guard = cancelAmo.indexOf("if (amoCancelInFlightRef.current) return;");
  const confirm = cancelAmo.indexOf("window.confirm(");
  const acquire = cancelAmo.indexOf("amoCancelInFlightRef.current = amoId;");
  const release = cancelAmo.lastIndexOf("amoCancelInFlightRef.current = null;");
  const finallyBlock = cancelAmo.slice(cancelAmo.indexOf("} finally {"));

  it("declares a dedicated ref next to the render indicator", () => {
    expect(source).toContain("const amoCancelInFlightRef = useRef(null);");
    expect(source).toContain("const [amoCancelInFlight, setAmoCancelInFlight] = useState(null);");
  });

  it("checks the ref, not the rendered state, before starting a cancellation", () => {
    expect(guard).toBeGreaterThan(-1);
    expect(cancelAmo).not.toContain("if (amoCancelInFlight) return;");
  });

  it("runs the guard before the dialog and before any await", () => {
    expect(guard).toBeLessThan(confirm);
    expect(confirm).toBeLessThan(acquire);
    // Acquired before the first asynchronous operation, so the whole request
    // is covered by the lock.
    expect(cancelAmo.indexOf("await cancelAmoOrder(amoId)")).toBeGreaterThan(acquire);
  });

  it("rejects a second attempt against any card while one cancel is in flight", () => {
    // The mutex is page-wide and not keyed by the card id: a click on a
    // DIFFERENT queued AMO is refused exactly like a second click on the same
    // one, because the guard runs before `amoId` is ever consulted.
    expect(cancelAmo.slice(guard, confirm)).not.toContain("amoId");
    // The id is recorded only for the render indicator, after the guard.
    expect(cancelAmo).toContain("amoCancelInFlightRef.current = amoId;");
  });

  it("does not acquire the lock when the confirmation is declined", () => {
    const confirmLine = cancelAmo.slice(confirm, cancelAmo.indexOf("\n", confirm));
    // The same statement that asks returns: a declined dialog exits before the
    // ref is written, so the next attempt is not blocked by a phantom lock.
    expect(confirmLine).toContain("return;");
    expect(acquire).toBeGreaterThan(confirm);
  });

  it("releases the lock and the indicator on every exit after acquisition", () => {
    expect(release).toBeGreaterThan(acquire);
    expect(finallyBlock).toContain("amoCancelInFlightRef.current = null;");
    expect(finallyBlock).toContain("setAmoCancelInFlight(null);");
    // Success, API failure, session expiry and unexpected throws all pass
    // through the one `finally`; no other exit clears the lock.
    expect(cancelAmo.split("amoCancelInFlightRef.current = null").length - 1).toBe(1);
  });

  it("keeps the state as the existing loading/disabled indicator", () => {
    expect(cancelAmo).toContain("setAmoCancelInFlight(amoId);");
    expect(source).toContain("cancelling={amoCancelInFlight === o.amo_id}");
    expect(source).toContain("cancelDisabled={Boolean(amoCancelInFlight)}");
  });
});
