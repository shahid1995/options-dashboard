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
  const renders = [];
  function Probe({ symbol, expiry, enabled }) {
    const state = useScenarioMatrix(symbol, expiry, enabled);
    latest = state;
    renders.push({
      symbol,
      expiry,
      enabled,
      payload: state.payload,
      loading: state.loading,
      error: state.error,
      sessionExpired: state.sessionExpired,
      noBrokerToken: state.noBrokerToken,
    });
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
  return { getState: () => latest, rerender: renderProps, renders };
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
    expect(probe.getState().noBrokerToken).toBe(false);
    expect(probe.getState().sessionExpired).toBe(false);
  });

  it("clears sessionExpired when a retry starts and when it succeeds", async () => {
    api.getScenarioMatrix.mockRejectedValueOnce({ response: { status: 401 } });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().sessionExpired).toBe(true);

    let resolveNext;
    api.getScenarioMatrix.mockImplementationOnce(
      () => new Promise((resolve) => { resolveNext = resolve; })
    );
    act(() => {
      probe.getState().reload();
    });
    expect(probe.getState().loading).toBe(true);
    expect(probe.getState().sessionExpired).toBe(false);
    expect(probe.getState().noBrokerToken).toBe(false);

    await act(async () => {
      resolveNext({ status: "ok", symbol: "NIFTY" });
      await Promise.resolve();
    });
    await flush();
    expect(probe.getState().loading).toBe(false);
    expect(probe.getState().payload).toEqual({ status: "ok", symbol: "NIFTY" });
    expect(probe.getState().sessionExpired).toBe(false);
    expect(probe.getState().noBrokerToken).toBe(false);
  });

  it("clears noBrokerToken when a retry starts and when it succeeds", async () => {
    api.getScenarioMatrix.mockRejectedValueOnce({ response: { status: 403 } });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().noBrokerToken).toBe(true);

    api.getScenarioMatrix.mockResolvedValueOnce({ status: "unavailable", reason: "no_data" });
    act(() => {
      probe.getState().reload();
    });
    expect(probe.getState().loading).toBe(true);
    expect(probe.getState().noBrokerToken).toBe(false);
    await flush();
    expect(probe.getState().noBrokerToken).toBe(false);
    expect(probe.getState().sessionExpired).toBe(false);
    expect(probe.getState().payload.reason).toBe("no_data");
  });

  it("keeps 401 and 403 mutually exclusive across retries", async () => {
    api.getScenarioMatrix.mockRejectedValueOnce({ response: { status: 401 } });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().sessionExpired).toBe(true);
    expect(probe.getState().noBrokerToken).toBe(false);

    api.getScenarioMatrix.mockRejectedValueOnce({ response: { status: 403 } });
    act(() => {
      probe.getState().reload();
    });
    await flush();
    expect(probe.getState().sessionExpired).toBe(false);
    expect(probe.getState().noBrokerToken).toBe(true);
  });

  it("ignores a stale auth failure after the key changes", async () => {
    let rejectFirst;
    api.getScenarioMatrix.mockImplementationOnce(
      () => new Promise((_, reject) => { rejectFirst = reject; })
    );
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().loading).toBe(true);

    api.getScenarioMatrix.mockResolvedValueOnce({ status: "ok", symbol: "BANKNIFTY" });
    probe.rerender({ symbol: "BANKNIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    expect(probe.getState().payload.symbol).toBe("BANKNIFTY");

    await act(async () => {
      rejectFirst({ response: { status: 401 } });
      await Promise.resolve();
    });
    await flush();
    expect(probe.getState().sessionExpired).toBe(false);
    expect(probe.getState().noBrokerToken).toBe(false);
    expect(probe.getState().error).toBeNull();
    expect(probe.getState().payload.symbol).toBe("BANKNIFTY");
  });

  it("ignores a stale success after the key changes", async () => {
    let resolveFirst;
    api.getScenarioMatrix.mockImplementationOnce(
      () => new Promise((resolve) => { resolveFirst = resolve; })
    );
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();

    let resolveSecond;
    api.getScenarioMatrix.mockImplementationOnce(
      () => new Promise((resolve) => { resolveSecond = resolve; })
    );
    probe.rerender({ symbol: "BANKNIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    await act(async () => {
      resolveFirst({ status: "ok", symbol: "NIFTY" });
      await Promise.resolve();
    });
    await flush();
    expect(probe.getState().payload).toBeNull();
    expect(probe.getState().loading).toBe(true);

    await act(async () => {
      resolveSecond({ status: "ok", symbol: "BANKNIFTY" });
      await Promise.resolve();
    });
    await flush();
    expect(probe.getState().payload.symbol).toBe("BANKNIFTY");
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
    expect(probe.getState().error).toBeNull();
    expect(probe.getState().sessionExpired).toBe(false);
    expect(probe.getState().noBrokerToken).toBe(false);
  });

  it("clears auth flags and payload when disabled after an auth failure", async () => {
    api.getScenarioMatrix.mockRejectedValueOnce({ response: { status: 401 } });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().sessionExpired).toBe(true);

    probe.rerender({ symbol: "NIFTY", expiry: "2026-12-29", enabled: false });
    expect(probe.getState().sessionExpired).toBe(false);
    expect(probe.getState().noBrokerToken).toBe(false);
    expect(probe.getState().loading).toBe(false);
    expect(probe.getState().payload).toBeNull();
  });

  it("does not fetch when expiry is missing", async () => {
    api.getScenarioMatrix.mockResolvedValue({ status: "ok" });
    mountProbe({ symbol: "NIFTY", expiry: null, enabled: true });
    await flush();
    expect(api.getScenarioMatrix).not.toHaveBeenCalled();
  });

  it("never exposes the previous symbol payload on the render where the symbol changes", async () => {
    api.getScenarioMatrix.mockResolvedValueOnce({ status: "ok", symbol: "NIFTY" });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().payload.symbol).toBe("NIFTY");

    let resolveSecond;
    api.getScenarioMatrix.mockImplementationOnce(
      () => new Promise((resolve) => { resolveSecond = resolve; })
    );
    probe.renders.length = 0;
    probe.rerender({ symbol: "BANKNIFTY", expiry: "2026-12-31", enabled: true });

    const bankRenders = probe.renders.filter((r) => r.symbol === "BANKNIFTY");
    expect(bankRenders.length).toBeGreaterThan(0);
    for (const render of bankRenders) {
      expect(render.payload).toBeNull();
    }

    await act(async () => {
      resolveSecond({ status: "ok", symbol: "BANKNIFTY" });
      await Promise.resolve();
    });
    await flush();
    expect(probe.getState().payload.symbol).toBe("BANKNIFTY");
  });

  it("never exposes the previous expiry payload on the render where expiry changes", async () => {
    api.getScenarioMatrix.mockResolvedValueOnce({ status: "ok", expiry_date: "2026-12-29" });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().payload.expiry_date).toBe("2026-12-29");

    let resolveSecond;
    api.getScenarioMatrix.mockImplementationOnce(
      () => new Promise((resolve) => { resolveSecond = resolve; })
    );
    probe.renders.length = 0;
    probe.rerender({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });

    const nextExpiryRenders = probe.renders.filter((r) => r.expiry === "2026-12-31");
    expect(nextExpiryRenders.length).toBeGreaterThan(0);
    for (const render of nextExpiryRenders) {
      expect(render.payload).toBeNull();
    }

    await act(async () => {
      resolveSecond({ status: "ok", expiry_date: "2026-12-31" });
      await Promise.resolve();
    });
    await flush();
    expect(probe.getState().payload.expiry_date).toBe("2026-12-31");
  });

  it("clears the previous error and exposes loading on the render where the symbol changes", async () => {
    api.getScenarioMatrix.mockRejectedValueOnce(new Error("Could not reach the server."));
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().error).toBe("Could not reach the server.");
    expect(probe.getState().loading).toBe(false);

    let resolveSecond;
    api.getScenarioMatrix.mockImplementationOnce(
      () => new Promise((resolve) => { resolveSecond = resolve; })
    );
    probe.renders.length = 0;
    probe.rerender({ symbol: "BANKNIFTY", expiry: "2026-12-31", enabled: true });

    const bankRenders = probe.renders.filter((r) => r.symbol === "BANKNIFTY");
    expect(bankRenders.length).toBeGreaterThan(0);
    expect(bankRenders[0].error).toBeNull();
    expect(bankRenders[0].loading).toBe(true);
    expect(bankRenders[0].sessionExpired).toBe(false);
    expect(bankRenders[0].noBrokerToken).toBe(false);
    for (const render of bankRenders) {
      expect(render.error).toBeNull();
    }

    await act(async () => {
      resolveSecond({ status: "ok", symbol: "BANKNIFTY" });
      await Promise.resolve();
    });
    await flush();
    expect(probe.getState().error).toBeNull();
    expect(probe.getState().payload.symbol).toBe("BANKNIFTY");
  });

  it("clears the previous sessionExpired flag on the render where the expiry changes", async () => {
    api.getScenarioMatrix.mockRejectedValueOnce({ response: { status: 401 } });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().sessionExpired).toBe(true);

    let resolveSecond;
    api.getScenarioMatrix.mockImplementationOnce(
      () => new Promise((resolve) => { resolveSecond = resolve; })
    );
    probe.renders.length = 0;
    probe.rerender({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });

    const nextExpiryRenders = probe.renders.filter((r) => r.expiry === "2026-12-31");
    expect(nextExpiryRenders.length).toBeGreaterThan(0);
    expect(nextExpiryRenders[0].sessionExpired).toBe(false);
    expect(nextExpiryRenders[0].noBrokerToken).toBe(false);
    expect(nextExpiryRenders[0].error).toBeNull();
    expect(nextExpiryRenders[0].loading).toBe(true);
    for (const render of nextExpiryRenders) {
      expect(render.sessionExpired).toBe(false);
    }

    await act(async () => {
      resolveSecond({ status: "ok", expiry_date: "2026-12-31" });
      await Promise.resolve();
    });
    await flush();
    expect(probe.getState().sessionExpired).toBe(false);
    expect(probe.getState().payload.expiry_date).toBe("2026-12-31");
  });

  it("clears the previous noBrokerToken flag on the render where the symbol changes", async () => {
    api.getScenarioMatrix.mockRejectedValueOnce({ response: { status: 403 } });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-29", enabled: true });
    await flush();
    expect(probe.getState().noBrokerToken).toBe(true);

    let resolveSecond;
    api.getScenarioMatrix.mockImplementationOnce(
      () => new Promise((resolve) => { resolveSecond = resolve; })
    );
    probe.renders.length = 0;
    probe.rerender({ symbol: "BANKNIFTY", expiry: "2026-12-31", enabled: true });

    const bankRenders = probe.renders.filter((r) => r.symbol === "BANKNIFTY");
    expect(bankRenders.length).toBeGreaterThan(0);
    expect(bankRenders[0].noBrokerToken).toBe(false);
    expect(bankRenders[0].sessionExpired).toBe(false);
    expect(bankRenders[0].error).toBeNull();
    expect(bankRenders[0].loading).toBe(true);
    for (const render of bankRenders) {
      expect(render.noBrokerToken).toBe(false);
    }

    await act(async () => {
      resolveSecond({ status: "ok", symbol: "BANKNIFTY" });
      await Promise.resolve();
    });
    await flush();
    expect(probe.getState().noBrokerToken).toBe(false);
    expect(probe.getState().payload.symbol).toBe("BANKNIFTY");
  });
});
