// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

vi.mock("./api", () => ({
  getChain: vi.fn(),
  chainWsUrl: vi.fn(() => "ws://test/chains/ws/NIFTY"),
  chainWsProtocols: vi.fn(() => undefined),
  isAuthError: (error) => error?.response?.status === 401,
}));

import { useChainFeed } from "./useChainFeed";
import * as api from "./api";

const mounted = [];

function mountProbe(props) {
  let latest = null;
  function Probe({ symbol, expiry, enabled }) {
    latest = useChainFeed(symbol, expiry, enabled);
    return null;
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

function forbidden(detail) {
  return { response: { status: 403, data: { detail } } };
}

const originalWebSocket = globalThis.WebSocket;

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  // Force the HTTP polling fallback so the tests can control chain responses.
  globalThis.WebSocket = vi.fn(function WebSocketStub() {
    throw new Error("websocket disabled in test");
  });
});

afterEach(() => {
  while (mounted.length) {
    const { root, container } = mounted.pop();
    act(() => root.unmount());
    container.remove();
  }
  globalThis.WebSocket = originalWebSocket;
});

describe("useChainFeed stale market-data errors", () => {
  it("clears the provider message when a symbol change has no expiry yet", async () => {
    api.getChain.mockRejectedValueOnce(forbidden("Old token error"));
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    expect(probe.getState().noBrokerMessage).toBe("Old token error");
    expect(probe.getState().noBrokerToken).toBe(true);

    probe.rerender({ symbol: "BANKNIFTY", expiry: null, enabled: true });
    await flush();

    expect(probe.getState().noBrokerMessage).toBeNull();
    expect(probe.getState().noBrokerToken).toBe(false);
    expect(api.getChain).toHaveBeenCalledTimes(1);
  });

  it("replaces the old provider message with a different subsequent 403", async () => {
    api.getChain
      .mockRejectedValueOnce(forbidden("Old token expired"))
      .mockRejectedValueOnce(forbidden("New token lacks market-data access"));
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    expect(probe.getState().noBrokerMessage).toBe("Old token expired");

    probe.rerender({ symbol: "BANKNIFTY", expiry: "2027-01-28", enabled: true });
    await flush();

    expect(probe.getState().noBrokerMessage).toBe("New token lacks market-data access");
    expect(probe.getState().noBrokerMessage).not.toContain("Old token expired");
  });

  it("clears the provider message when fresh chain data succeeds", async () => {
    const fresh = { symbol: "BANKNIFTY", underlying_spot_price: 52000 };
    api.getChain
      .mockRejectedValueOnce(forbidden("Old token expired"))
      .mockResolvedValueOnce(fresh);
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    expect(probe.getState().noBrokerMessage).toBe("Old token expired");
    expect(probe.getState().noBrokerToken).toBe(true);

    probe.rerender({ symbol: "BANKNIFTY", expiry: "2027-01-28", enabled: true });
    await flush();

    expect(probe.getState().chain).toEqual(fresh);
    expect(probe.getState().noBrokerMessage).toBeNull();
    expect(probe.getState().noBrokerToken).toBe(false);
    expect(probe.getState().error).toBeNull();
  });
});
