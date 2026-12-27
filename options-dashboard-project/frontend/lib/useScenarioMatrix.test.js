// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

vi.mock("./api", () => ({
  getScenarioMatrix: vi.fn(),
  isAuthError: (e) => e?.response?.status === 401,
}));

import { useScenarioMatrix } from "./useScenarioMatrix";
import * as api from "./api";

const mounted = [];

function mountProbe(props) {
  let latest = null;
  function Probe({ symbol, expiry, enabled }) {
    const state = useScenarioMatrix(symbol, expiry, enabled);
    latest = state;
    return React.createElement("div", null, state.loading ? "loading" : "ready");
  }
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const renderProps = (nextProps) => {
    act(() => {
      root.render(React.createElement(Probe, nextProps));
    });
  };
  renderProps(props);
  mounted.push({ root, container });
  return { getState: () => latest, rerender: renderProps };
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
  });
  await act(async () => {
    await Promise.resolve();
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
});

afterEach(() => {
  while (mounted.length) {
    const { root, container } = mounted.pop();
    act(() => root.unmount());
    container.remove();
  }
});

describe("useScenarioMatrix", () => {
  it("does not fetch while disabled or without symbol/expiry", async () => {
    api.getScenarioMatrix.mockResolvedValue({ status: "ok" });
    mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: false });
    await flush();
    expect(api.getScenarioMatrix).not.toHaveBeenCalled();
  });

  it("fetches once when enabled and exposes the payload", async () => {
    const payload = { status: "ok", rows: [] };
    api.getScenarioMatrix.mockResolvedValue(payload);
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(api.getScenarioMatrix).toHaveBeenCalledTimes(1);
    expect(api.getScenarioMatrix).toHaveBeenCalledWith("NIFTY", "2026-12-29");
    expect(probe.getState().payload).toEqual(payload);
    expect(probe.getState().loading).toBe(false);
    expect(probe.getState().error).toBeNull();
  });

  it("supports manual reload without polling", async () => {
    api.getScenarioMatrix.mockResolvedValue({ status: "unavailable", reason: "no_data" });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(api.getScenarioMatrix).toHaveBeenCalledTimes(1);

    act(() => {
      probe.getState().reload();
    });
    await flush();
    expect(api.getScenarioMatrix).toHaveBeenCalledTimes(2);
    expect(probe.getState().payload.reason).toBe("no_data");
  });

  it("surfaces auth and broker-token states without generic errors", async () => {
    api.getScenarioMatrix.mockRejectedValue({ response: { status: 401 } });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().sessionExpired).toBe(true);
    expect(probe.getState().noBrokerToken).toBe(false);
    expect(probe.getState().error).toBeNull();
  });

  it("maps 403 to noBrokerToken and other failures to a safe error message", async () => {
    api.getScenarioMatrix.mockRejectedValueOnce({ response: { status: 403 } });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().noBrokerToken).toBe(true);
    expect(probe.getState().error).toBeNull();

    api.getScenarioMatrix.mockRejectedValueOnce(new Error("Could not reach the server."));
    act(() => {
      probe.getState().reload();
    });
    await flush();
    expect(probe.getState().error).toBe("Could not reach the server.");
  });

  it("clears and refetches when symbol or expiry changes", async () => {
    api.getScenarioMatrix.mockResolvedValueOnce({ status: "ok", symbol: "NIFTY" });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().payload.symbol).toBe("NIFTY");

    let resolveNext;
    api.getScenarioMatrix.mockImplementationOnce(
      () => new Promise((resolve) => { resolveNext = resolve; })
    );
    probe.rerender({ symbol: "BANKNIFTY", expiry: "2026-12-31", enabled: true });
    expect(probe.getState().payload).toBeNull();
    expect(probe.getState().loading).toBe(true);

    await act(async () => {
      resolveNext({ status: "ok", symbol: "BANKNIFTY" });
      await Promise.resolve();
    });
    await flush();
    expect(api.getScenarioMatrix).toHaveBeenLastCalledWith("BANKNIFTY", "2026-12-31");
    expect(probe.getState().payload.symbol).toBe("BANKNIFTY");
  });

  it("clears the payload and stops fetching when disabled (leaving Analytics view)", async () => {
    api.getScenarioMatrix.mockResolvedValueOnce({ status: "ok", symbol: "NIFTY" });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(api.getScenarioMatrix).toHaveBeenCalledTimes(1);

    probe.rerender({ symbol: "NIFTY", expiry: "2026-12-29", enabled: false });
    expect(api.getScenarioMatrix).toHaveBeenCalledTimes(1);
    expect(probe.getState().payload).toBeNull();
    expect(probe.getState().loading).toBe(false);
  });
});
