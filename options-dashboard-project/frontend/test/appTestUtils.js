import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";
import { vi } from "vitest";

/**
 * Shared harness for the authenticated-app jsdom tests.
 *
 * Several page tests (Home, My Strategies, Paper Desk, GEX) all mount a client
 * component with real hooks, flush the async effects, and unmount afterwards.
 * Keeping that harness in one place avoids five copies drifting apart.
 */

/** Creates a mount/flush/unmount harness bound to one component. */
export function createMounter(Component) {
  const mounted = [];

  function mount() {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    act(() => root.render(React.createElement(Component)));
    mounted.push({ root, container });
    return { container, root };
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

  function unmountAll() {
    while (mounted.length) {
      const { root, container } = mounted.pop();
      act(() => root.unmount());
      container.remove();
    }
  }

  return { mount, flush, unmountAll, mounted };
}

/** jsdom does not implement matchMedia; give components a desktop-ish stub. */
export function stubMatchMedia(matches = false) {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches,
    media: query,
    onchange: null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

/** Clicks an element inside an act() so React state updates settle. */
export function click(el) {
  act(() => {
    el.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
}

/** Sets a controlled input's value and fires the React-visible input event. */
export function typeInto(input, value) {
  act(() => {
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
    setter.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
