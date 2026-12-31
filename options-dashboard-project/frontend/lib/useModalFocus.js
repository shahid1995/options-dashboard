"use client";
import { useEffect, useRef } from "react";

// =============================================================================
// Shared modal focus management (mirrors components/public/AuthModal.js).
// =============================================================================
// One hook so every dialog behaves the same way instead of each component
// re-implementing focus handling:
//   - moves focus inside the dialog when it opens,
//   - keeps Tab / Shift+Tab cycling within the dialog,
//   - closes on Escape,
//   - restores focus to the element that opened the dialog on close/unmount.

// Focusable descendants, in DOM order, excluding disabled / hidden controls.
export function getFocusable(container) {
  if (!container) return [];
  const selector = [
    "a[href]",
    "button:not([disabled])",
    "input:not([disabled])",
    "select:not([disabled])",
    "textarea:not([disabled])",
    "[tabindex]:not([tabindex='-1'])",
  ].join(",");
  return Array.from(container.querySelectorAll(selector)).filter(
    (el) =>
      el.tabIndex !== -1 &&
      !el.hasAttribute("disabled") &&
      !el.hasAttribute("hidden") &&
      el.getAttribute("aria-hidden") !== "true",
  );
}

// `active` opens/closes the trap; `containerRef` points at the dialog element;
// `onClose` runs on Escape. Returns a ref to capture the opener on mousedown,
// or the hook itself records document.activeElement at open time.
export function useModalFocus(active, containerRef, onClose) {
  const onCloseRef = useRef(onClose);
  // Update the ref in an effect to avoid render-time mutation.
  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);
  const openerRef = useRef(null);

  useEffect(() => {
    if (!active) return undefined;

    // Remember the element that opened the dialog (the focused element at open).
    openerRef.current = typeof document !== "undefined" ? document.activeElement : null;

    const panel = containerRef.current;
    const focusables = getFocusable(panel);
    const target = focusables[0] || panel;
    target?.focus?.();

    const onKeyDown = (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onCloseRef.current?.();
        return;
      }
      if (e.key !== "Tab") return;
      const currentPanel = containerRef.current;
      const items = getFocusable(currentPanel);
      if (items.length === 0) {
        e.preventDefault();
        currentPanel?.focus?.();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      const current = document.activeElement;
      if (e.shiftKey) {
        if (current === first || !currentPanel.contains(current)) {
          e.preventDefault();
          last.focus();
        }
      } else if (current === last || !currentPanel.contains(current)) {
        e.preventDefault();
        first.focus();
      }
    };

    const onFocusIn = (e) => {
      const currentPanel = containerRef.current;
      if (!currentPanel || currentPanel.contains(e.target)) return;
      const first = getFocusable(currentPanel)[0] || currentPanel;
      first.focus?.();
    };

    document.addEventListener("keydown", onKeyDown);
    document.addEventListener("focusin", onFocusIn);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      document.removeEventListener("focusin", onFocusIn);
      const opener = openerRef.current;
      if (opener && typeof opener.focus === "function" && document.contains(opener)) {
        opener.focus();
      }
    };
  }, [active, containerRef]);
}
