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
let wsInstances = [];
let originalWebSocket;

class FakeWebSocket {
  constructor() {
    this.onmessage = null;
    this.onclose = null;
    this.onerror = null;
    this.closed = false;
    wsInstances.push(this);
  }
  send() {}
  close() {
    if (this.closed) return;
    this.closed = true;
    if (this.onclose) this.onclose({ code: 1000 });
  }
}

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

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  wsInstances = [];
  originalWebSocket = globalThis.WebSocket;
  globalThis.WebSocket = FakeWebSocket;
});

afterEach(() => {
  while (mounted.length) {
    const { root, container } = mounted.pop();
    act(() => root.unmount());
    container.remove();
  }
  globalThis.WebSocket = originalWebSocket;
  vi.useRealTimers();
});

describe("useChainFeed useful-data filtering", () => {
  it("ignores an empty keep-alive", async () => {
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];
    act(() => {
      ws.onmessage({ data: "   " });
    });
    expect(probe.getState().mode).not.toBe("live");
    expect(probe.getState().chain).toBeNull();
  });

  it("ignores malformed JSON", async () => {
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];
    act(() => {
      ws.onmessage({ data: "{not json" });
    });
    expect(probe.getState().mode).not.toBe("live");
    expect(probe.getState().chain).toBeNull();
  });

  it("ignores an irrelevant payload", async () => {
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];
    act(() => {
      ws.onmessage({ data: JSON.stringify({ foo: "bar" }) });
    });
    expect(probe.getState().mode).not.toBe("live");
    expect(probe.getState().chain).toBeNull();
  });

  it("switches to live mode on a valid chain payload", async () => {
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];
    act(() => {
      ws.onmessage({ data: JSON.stringify({ chain: [{ strike: 25000 }] }) });
    });
    expect(probe.getState().mode).toBe("live");
    expect(probe.getState().chain).toEqual({ chain: [{ strike: 25000 }] });
  });
});

describe("useChainFeed no-data fallback", () => {
  it("falls back to polling after the no-data timeout", async () => {
    vi.useFakeTimers();
    api.getChain.mockResolvedValue({ chain: [{ strike: 1 }] });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];

    vi.advanceTimersByTime(8000);
    await flush();

    expect(probe.getState().mode).toBe("polling");
    expect(api.getChain).toHaveBeenCalled();
    expect(ws.closed).toBe(true);
  });

  it("repeated empty messages do not suppress fallback", async () => {
    vi.useFakeTimers();
    api.getChain.mockResolvedValue({ chain: [{ strike: 1 }] });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];

    for (let i = 0; i < 5; i++) {
      act(() => {
        ws.onmessage({ data: "   " });
      });
    }
    vi.advanceTimersByTime(8000);
    await flush();

    expect(probe.getState().mode).toBe("polling");
    expect(api.getChain).toHaveBeenCalled();
  });
});

describe("useChainFeed empty-chain rejection", () => {
  it("does not set live mode for an empty chain", async () => {
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];
    act(() => {
      ws.onmessage({ data: JSON.stringify({ chain: [] }) });
    });
    expect(probe.getState().mode).not.toBe("live");
    expect(probe.getState().chain).toBeNull();
  });

  it("does not clear the no-data timer for an empty chain", async () => {
    vi.useFakeTimers();
    api.getChain.mockResolvedValue({ chain: [{ strike: 1 }] });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];
    act(() => {
      ws.onmessage({ data: JSON.stringify({ chain: [] }) });
    });
    // timer still active: advancing time triggers fallback
    vi.advanceTimersByTime(8000);
    await flush();
    expect(probe.getState().mode).toBe("polling");
    expect(api.getChain).toHaveBeenCalled();
  });

  it("switches to live on a subsequent valid nonempty chain", async () => {
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];
    act(() => {
      ws.onmessage({ data: JSON.stringify({ chain: [] }) });
    });
    expect(probe.getState().mode).not.toBe("live");
    act(() => {
      ws.onmessage({ data: JSON.stringify({ chain: [{ strike: 25000 }] }) });
    });
    expect(probe.getState().mode).toBe("live");
    expect(probe.getState().chain).toEqual({ chain: [{ strike: 25000 }] });
  });

  it("repeated empty chains do not suppress HTTP fallback", async () => {
    vi.useFakeTimers();
    api.getChain.mockResolvedValue({ chain: [{ strike: 1 }] });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];
    for (let i = 0; i < 5; i++) {
      act(() => {
        ws.onmessage({ data: JSON.stringify({ chain: [] }) });
      });
    }
    vi.advanceTimersByTime(8000);
    await flush();
    expect(probe.getState().mode).toBe("polling");
    expect(api.getChain).toHaveBeenCalled();
  });

  it("does not overwrite previously confirmed chain data", async () => {
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];
    act(() => {
      ws.onmessage({ data: JSON.stringify({ chain: [{ strike: 1 }] }) });
    });
    const before = probe.getState().chain;
    act(() => {
      ws.onmessage({ data: JSON.stringify({ chain: [] }) });
    });
    expect(probe.getState().chain).toEqual(before);
  });
});

describe("useChainFeed cleanup and polling", () => {
  it("cleans up the websocket on unmount", async () => {
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];
    const { root, container } = mounted.pop();
    act(() => root.unmount());
    container.remove();
    expect(ws.closed).toBe(true);
  });

  it("closes the previous websocket on symbol change", async () => {
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const firstWs = wsInstances[0];
    probe.rerender({ symbol: "BANKNIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    expect(firstWs.closed).toBe(true);
  });

  it("starts only one polling interval when websocket is unavailable", async () => {
    globalThis.WebSocket = vi.fn(function WebSocketStub() {
      throw new Error("websocket disabled in test");
    });
    vi.useFakeTimers();
    api.getChain.mockResolvedValue({ chain: [{ strike: 1 }] });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();

    expect(api.getChain).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(5000);
    await flush();
    expect(api.getChain).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(5000);
    await flush();
    expect(api.getChain).toHaveBeenCalledTimes(3);
  });
});

describe("useChainFeed late websocket after polling fallback", () => {
  it("keeps polling mode and HTTP data after a late websocket message", async () => {
    vi.useFakeTimers();
    api.getChain.mockResolvedValue({ chain: [{ strike: 1 }] });
    const probe = mountProbe({ symbol: "NIFTY", expiry: "2026-12-31", enabled: true });
    await flush();
    const ws = wsInstances[0];

    vi.advanceTimersByTime(8000);
    await flush();

    expect(probe.getState().mode).toBe("polling");
    expect(probe.getState().chain).toEqual({ chain: [{ strike: 1 }] });

    const callsBefore = api.getChain.mock.calls.length;

    act(() => {
      ws.onmessage({ data: JSON.stringify({ chain: [{ strike: 999 }] }) });
    });

    expect(probe.getState().mode).toBe("polling");
    expect(probe.getState().chain).toEqual({ chain: [{ strike: 1 }] });

    vi.advanceTimersByTime(5000);
    await flush();

    expect(api.getChain.mock.calls.length).toBe(callsBefore + 1);
  });
});
