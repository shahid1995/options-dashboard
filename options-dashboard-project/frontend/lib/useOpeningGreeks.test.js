// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

vi.mock("./api", () => ({
  getOpeningGreeks: vi.fn(),
  isAuthError: (error) => error?.response?.status === 401,
}));

import { useOpeningGreeks } from "./useOpeningGreeks";
import * as api from "./api";
import workbook from "./dashboard/__tests__/fixtures/workbookGreekBlock.json";

const baseline = workbook.baseline;
const mounted = [];

function mountHook(initialLiveSpot) {
  let latest = null;
  function Probe({ liveSpot }) {
    latest = useOpeningGreeks("NIFTY", true, liveSpot);
    return null;
  }
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const render = (liveSpot) => {
    act(() => {
      root.render(React.createElement(Probe, { liveSpot }));
    });
  };
  render(initialLiveSpot);
  mounted.push({ root, container });
  return { getState: () => latest, rerender: render };
}

async function flush() {
  for (let i = 0; i < 4; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2027-01-05T04:00:00.000Z"));
});

afterEach(() => {
  while (mounted.length) {
    const { root, container } = mounted.pop();
    act(() => root.unmount());
    container.remove();
  }
  vi.useRealTimers();
});

describe("useOpeningGreeks dynamic extension", () => {
  it("applies an outside-coverage extension response without an undeclared-state failure", async () => {
    api.getOpeningGreeks.mockResolvedValue(baseline);
    const hook = mountHook(25800);

    await flush();

    expect(api.getOpeningGreeks).toHaveBeenCalledTimes(2);
    expect(api.getOpeningGreeks).toHaveBeenNthCalledWith(1, "NIFTY");
    expect(api.getOpeningGreeks).toHaveBeenNthCalledWith(2, "NIFTY", 25800);
    const state = hook.getState();
    expect(state.extension.required).toBe(false);
    expect(state.extension.covered).toBe(true);
    expect(state.extension.error).toBeNull();
  });
});
