// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React, { useEffect } from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

vi.mock("@/lib/api", () => ({
  getExpiries: vi.fn(),
  isAuthError: (error) => error?.response?.status === 401,
}));

import { useExpirySelection } from "@/lib/useExpirySelection";
import { getExpiries } from "@/lib/api";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function Harness({ symbol, loggedIn = true, onAuthError = vi.fn(), onState }) {
  const state = useExpirySelection(symbol, loggedIn, { onAuthError });
  useEffect(() => {
    onState(state);
  });
  return null;
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
  await act(async () => {
    await Promise.resolve();
  });
}

describe("useExpirySelection", () => {
  let container;
  let root;
  let state;

  beforeEach(() => {
    vi.clearAllMocks();
    getExpiries.mockReset();
    container = document.createElement("div");
    document.body.appendChild(container);
    state = null;
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    container.remove();
  });

  function render(props) {
    act(() => {
      root.render(<Harness {...props} onState={(next) => (state = next)} />);
    });
  }

  it("exposes a non-auth error, then recovers on retry with the symbol argument", async () => {
    getExpiries
      .mockRejectedValueOnce(new Error("network down"))
      .mockResolvedValueOnce({ expiries: ["2026-12-31"] });
    render({ symbol: "NIFTY" });
    await flush();

    expect(getExpiries).toHaveBeenCalledWith("NIFTY");
    expect(state.expiryError).toBe("network down");
    expect(state.expiryLoading).toBe(false);

    await act(async () => {
      await state.retryExpiries();
    });
    await flush();

    expect(getExpiries).toHaveBeenCalledTimes(2);
    expect(getExpiries).toHaveBeenNthCalledWith(2, "NIFTY");
    expect(state.expiryError).toBeNull();
    expect(state.expiry).toBe("2026-12-31");
  });

  it("does not clear the error while a retry is pending", async () => {
    const retry = deferred();
    getExpiries
      .mockRejectedValueOnce(new Error("service unavailable"))
      .mockImplementationOnce(() => retry.promise);
    render({ symbol: "NIFTY" });
    await flush();
    expect(state.expiryError).toBe("service unavailable");

    let pending;
    act(() => {
      pending = state.retryExpiries();
    });
    await flush();
    expect(state.expiryError).toBe("service unavailable");
    expect(state.expiryLoading).toBe(true);

    await act(async () => {
      retry.resolve({ expiries: [] });
      await pending;
    });
    await flush();
    expect(state.expiryError).toBeNull();
    expect(state.expiries).toEqual([]);
    expect(state.expiry).toBeNull();
  });

  it("ignores a duplicate retry while a request is in flight", async () => {
    const pending = deferred();
    getExpiries.mockImplementationOnce(() => pending.promise);
    render({ symbol: "NIFTY" });
    await flush();

    act(() => {
      void state.retryExpiries();
      void state.retryExpiries();
    });
    await flush();
    expect(getExpiries).toHaveBeenCalledTimes(1);

    await act(async () => {
      pending.resolve({ expiries: ["2026-12-31"] });
    });
    await flush();
    expect(getExpiries).toHaveBeenCalledTimes(1);
  });

  it("lets a new symbol win over its older pending request and clears the old error", async () => {
    const nifty = deferred();
    const bank = deferred();
    getExpiries.mockImplementation((symbol) =>
      symbol === "NIFTY" ? nifty.promise : bank.promise
    );
    render({ symbol: "NIFTY" });
    await flush();

    render({ symbol: "BANKNIFTY" });
    await flush();
    expect(state.expiryError).toBeNull();
    expect(state.expiries).toEqual([]);

    await act(async () => {
      bank.resolve({ expiries: ["2026-01-29"] });
    });
    await flush();
    expect(state.expiry).toBe("2026-01-29");

    await act(async () => {
      nifty.resolve({ expiries: ["2026-12-31"] });
    });
    await flush();
    expect(state.expiry).toBe("2026-01-29");
    expect(state.expiries).toEqual(["2026-01-29"]);
  });

  it("routes an auth failure to the session-expired callback, not to a data error", async () => {
    const onAuthError = vi.fn();
    getExpiries.mockRejectedValueOnce({ response: { status: 401 }, message: "expired" });
    render({ symbol: "NIFTY", onAuthError });
    await flush();

    expect(onAuthError).toHaveBeenCalledTimes(1);
    expect(state.expiryError).toBeNull();
  });
});
