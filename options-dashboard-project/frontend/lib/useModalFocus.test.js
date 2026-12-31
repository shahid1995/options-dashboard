// Shared modal focus hook — keyboard focus behavior for the paper dialogs.
//
// Exercises the real hook against a jsdom document so the tests match how the
// dialogs behave in the browser: initial focus, Tab/Shift+Tab containment,
// Escape to close, focus restoration, and background focus containment.
// @vitest-environment jsdom
import { describe, it, expect, afterEach, beforeAll } from "vitest";
import React, { useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";
import { useModalFocus } from "./useModalFocus";

// React 18 act() needs this flag when the test environment is not the React
// testing preset (vitest runs with globalThis.IS_REACT_ACT_ENVIRONMENT unset).
beforeAll(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
});

function Dialog({ open, onClose }) {
  const ref = useRef(null);
  useModalFocus(open, ref, onClose);
  if (!open) return null;
  return (
    <div ref={ref} tabIndex={-1} role="dialog" aria-modal="true" aria-label="Test dialog">
      <button id="first">First</button>
      <button id="last">Last</button>
    </div>
  );
}

function Harness({ initiallyOpen = false, onClose }) {
  const [open, setOpen] = useState(initiallyOpen);
  return (
    <div>
      <button id="opener" onClick={() => setOpen(true)}>Open</button>
      <div id="background"><button id="bg">Background</button></div>
      <Dialog open={open} onClose={() => { setOpen(false); onClose?.(); }} />
    </div>
  );
}

let container;
let root;

function mount(element) {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => { root.render(element); });
}

afterEach(() => {
  act(() => { root?.unmount(); });
  container?.remove();
  document.body.innerHTML = "";
});

function pressTab(shift = false) {
  const event = new KeyboardEvent("keydown", { key: "Tab", shiftKey: shift, bubbles: true, cancelable: true });
  act(() => { document.dispatchEvent(event); });
  return event;
}

function pressEscape() {
  const event = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
  act(() => { document.dispatchEvent(event); });
  return event;
}

describe("useModalFocus", () => {
  it("moves focus inside the dialog when it opens", () => {
    mount(<Harness />);
    act(() => { container.querySelector("#opener").focus(); });
    expect(document.activeElement.id).toBe("opener");

    act(() => { container.querySelector("#opener").click(); });
    const dialog = container.querySelector('[role="dialog"]');
    expect(dialog).toBeTruthy();
    expect(dialog.contains(document.activeElement)).toBe(true);
    expect(document.activeElement.id).toBe("first");
  });

  it("wraps Tab from the last control to the first", () => {
    mount(<Harness initiallyOpen />);
    act(() => { container.querySelector("#last").focus(); });
    pressTab(false);
    expect(document.activeElement.id).toBe("first");
  });

  it("wraps Shift+Tab from the first control to the last", () => {
    mount(<Harness initiallyOpen />);
    act(() => { container.querySelector("#first").focus(); });
    pressTab(true);
    expect(document.activeElement.id).toBe("last");
  });

  it("pulls background focus back into the dialog", () => {
    mount(<Harness initiallyOpen />);
    act(() => { container.querySelector("#bg").focus(); });
    // focusin handler redirects focus back inside the dialog
    act(() => { document.dispatchEvent(new FocusEvent("focusin", { bubbles: true })); });
    const dialog = container.querySelector('[role="dialog"]');
    expect(dialog.contains(document.activeElement)).toBe(true);
  });

  it("closes on Escape", () => {
    let closed = false;
    mount(<Harness initiallyOpen onClose={() => { closed = true; }} />);
    pressEscape();
    expect(closed).toBe(true);
    expect(container.querySelector('[role="dialog"]')).toBeNull();
  });

  it("restores focus to the opener when the dialog closes", () => {
    mount(<Harness />);
    const opener = container.querySelector("#opener");
    act(() => { opener.focus(); });
    act(() => { opener.click(); });
    expect(container.querySelector('[role="dialog"]')).toBeTruthy();

    // Close via the parent's state (Escape path).
    pressEscape();
    expect(document.activeElement.id).toBe("opener");
  });
});
