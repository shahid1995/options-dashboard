// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, click, stubMatchMedia } from "@/test/appTestUtils";

vi.mock("@/lib/api", () => ({
  getStatus: vi.fn(),
  getPaperOrdersFiltered: vi.fn(),
  getPaperOrderCounts: vi.fn(),
  isAuthError: (e) => e?.response?.status === 401,
}));
vi.mock("@/lib/session", () => ({ captureSessionFromUrl: vi.fn() }));

import OrdersPage from "./OrdersView";
import * as api from "@/lib/api";

const FILLED_ORDER = {
  id: 1,
  client_order_id: "cli-1",
  symbol: "NIFTY",
  expiry: "2026-08-21",
  strike: 25000,
  option_type: "call",
  action: "buy",
  quantity: 1,
  filled_quantity: 1,
  fill_price: 150,
  status: "FILLED",
  created_at: "2026-08-18T10:00:00Z",
};

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function tabBadge(container, label) {
  const tab = [...container.querySelectorAll("button")].find((button) =>
    button.textContent.includes(label)
  );
  return tab?.querySelector("span")?.textContent ?? null;
}

function findButton(container, text) {
  return [...container.querySelectorAll("button")].find((button) =>
    button.textContent.trim().includes(text)
  );
}

let mounted = [];

function mountPage(Component = OrdersPage) {
  const harness = createMounter(Component);
  mounted.push(harness);
  const { container } = harness.mount();
  return { harness, container };
}

beforeEach(() => {
  vi.clearAllMocks();
  mounted = [];
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia(false);
  api.getStatus.mockResolvedValue({ logged_in: true });
  api.getPaperOrdersFiltered.mockResolvedValue([FILLED_ORDER]);
  api.getPaperOrderCounts.mockResolvedValue({ FILLED: 1 });
});

afterEach(() => {
  mounted.forEach(({ unmountAll }) => unmountAll());
});

describe("OrdersView — count availability", () => {
  it("shows unavailable counts instead of zero beside populated order rows", async () => {
    const counts = deferred();
    api.getPaperOrderCounts.mockImplementationOnce(() => counts.promise);
    const { harness, container } = mountPage();
    await harness.flush();

    expect(container.textContent).toContain("FILLED");
    expect(tabBadge(container, "All Orders")).toBe("…");

    counts.reject(new Error("counts service down"));
    await harness.flush();

    expect(tabBadge(container, "All Orders")).toBe("—");
    expect(tabBadge(container, "Executed")).toBe("—");
    expect(tabBadge(container, "Open")).toBe("—");
    expect(container.textContent).toContain("counts service down");
    expect(findButton(container, "Retry counts")).toBeTruthy();
  });

  it("renders confirmed zero counts as zero", async () => {
    api.getPaperOrderCounts.mockResolvedValue({});
    api.getPaperOrdersFiltered.mockResolvedValue([]);
    const { harness, container } = mountPage();
    await harness.flush();

    expect(tabBadge(container, "All Orders")).toBe("0");
    expect(tabBadge(container, "Open")).toBe("0");
    expect(tabBadge(container, "Executed")).toBe("0");
    expect(tabBadge(container, "Rejected")).toBe("0");
    expect(tabBadge(container, "Cancelled")).toBe("0");
  });

  it("retries counts independently of the order-row request", async () => {
    api.getPaperOrderCounts
      .mockRejectedValueOnce(new Error("counts service down"))
      .mockResolvedValueOnce({ FILLED: 1 });
    api.getPaperOrdersFiltered.mockResolvedValue([FILLED_ORDER]);
    const { harness, container } = mountPage();
    await harness.flush();

    expect(tabBadge(container, "Executed")).toBe("—");
    const orderRequestCount = api.getPaperOrdersFiltered.mock.calls.length;

    click(findButton(container, "Retry counts"));
    await harness.flush();

    expect(api.getPaperOrderCounts).toHaveBeenCalledTimes(2);
    expect(api.getPaperOrdersFiltered).toHaveBeenCalledTimes(orderRequestCount);
    expect(tabBadge(container, "All Orders")).toBe("1");
    expect(tabBadge(container, "Executed")).toBe("1");
    expect(container.textContent).not.toContain("counts service down");
  });

  it("ignores a stale count response from a superseded retry", async () => {
    const staleRetry = deferred();
    api.getPaperOrderCounts
      .mockRejectedValueOnce(new Error("counts service down"))
      .mockImplementationOnce(() => staleRetry.promise)
      .mockResolvedValueOnce({ FILLED: 2 });
    const { harness, container } = mountPage();
    await harness.flush();

    click(findButton(container, "Retry counts"));
    await harness.flush();
    expect(api.getPaperOrderCounts).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("Retrying order counts");

    // A second retry supersedes the first retry while it is still pending.
    click(findButton(container, "Retry counts"));
    await harness.flush();
    expect(api.getPaperOrderCounts).toHaveBeenCalledTimes(3);
    expect(tabBadge(container, "Executed")).toBe("2");

    staleRetry.resolve({ FILLED: 9 });
    await harness.flush();
    expect(tabBadge(container, "Executed")).toBe("2");
  });
});
