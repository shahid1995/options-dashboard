// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React, { useState, act } from "react";
import { createMounter } from "@/test/appTestUtils";
import TabBar from "./TabBar";

function Harness() {
  const [active, setActive] = useState("overview");
  return (
    <TabBar
      label="Test views"
      idPrefix="test"
      tabs={[
        { key: "overview", label: "Overview" },
        { key: "chain", label: "Option Chain" },
        { key: "watchlists", label: "Watchlists" },
      ]}
      active={active}
      onChange={setActive}
    />
  );
}

describe("TabBar keyboard interaction", () => {
  let harness;
  let container;

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    harness = createMounter(Harness);
    ({ container } = harness.mount());
  });

  afterEach(() => harness.unmountAll());

  it("keeps only the selected tab in the Tab sequence and links it to a panel", () => {
    const tabs = [...container.querySelectorAll('[role="tab"]')];
    expect(tabs.map((tab) => tab.getAttribute("tabindex"))).toEqual(["0", "-1", "-1"]);
    expect(tabs[0].getAttribute("aria-controls")).toBe("test-panel-overview");
  });

  it("supports ArrowLeft/Right and Home/End with focus and selection", () => {
    const tabs = [...container.querySelectorAll('[role="tab"]')];
    tabs[0].focus();
    act(() => tabs[0].dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })));
    expect(document.activeElement.textContent).toBe("Option Chain");
    expect(container.querySelector('[role="tab"][aria-selected="true"]').textContent).toBe("Option Chain");

    const active = container.querySelector('[role="tab"][aria-selected="true"]');
    act(() => active.dispatchEvent(new KeyboardEvent("keydown", { key: "End", bubbles: true })));
    expect(document.activeElement.textContent).toBe("Watchlists");
    const last = container.querySelector('[role="tab"][aria-selected="true"]');
    act(() => last.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })));
    expect(document.activeElement.textContent).toBe("Overview");
    const first = container.querySelector('[role="tab"][aria-selected="true"]');
    act(() => first.dispatchEvent(new KeyboardEvent("keydown", { key: "Home", bubbles: true })));
    expect(document.activeElement.textContent).toBe("Overview");
  });
});
