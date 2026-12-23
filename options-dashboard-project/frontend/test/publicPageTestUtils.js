import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect } from "vitest";

/**
 * Shared helpers for the public landing-page test files.
 *
 * `vi.mock()` calls are hoisted above imports, so a test file cannot reference
 * an imported factory directly. Load these factories with a dynamic import
 * inside the mock factory instead:
 *
 *   vi.mock("@/lib/ui", async () => (await import("@/test/publicPageTestUtils")).libUiMock());
 */

/** Mock for "@/lib/ui". `pathname: true` adds the `usePathname` export. */
export function libUiMock({ pathname = false } = {}) {
  return {
    useIsMobile: () => false,
    ...(pathname ? { usePathname: () => "/" } : {}),
    C: {},
    SYMBOLS: [],
    LOT_SIZES: {},
    fmtIN: (n) => (n != null ? String(n) : "-"),
  };
}

/** Minimal "@/lib/ui" mock for components that only read `C`. */
export function footerLibUiMock() {
  return { C: {} };
}

/** Mock for "next/navigation". `pathname: true` adds the `usePathname` export. */
export function navigationMock({ pathname = false } = {}) {
  return {
    ...(pathname ? { usePathname: () => "/" } : {}),
    useSearchParams: () => ({ get: () => null }),
  };
}

/** Mock for "@/components/public/AuthModalContext" with a no-op `open()`. */
export function authModalMock() {
  const AuthModalContext = React.createContext({ open: () => {} });
  return {
    default: function AuthModalProvider({ children }) {
      return React.createElement(AuthModalContext.Provider, { value: { open: () => {} } }, children);
    },
    useAuthModal: () => ({ open: () => {} }),
  };
}

/** Server-renders a React component to static markup. */
export function renderPublic(Component, props) {
  return renderToStaticMarkup(React.createElement(Component, props));
}

/** Asserts that every expected string appears in the rendered markup. */
export function expectContains(html, values, context) {
  const list = Array.isArray(values) ? values : [values];
  for (const value of list) {
    expect(html, context ? `${context}: ${value}` : undefined).toContain(value);
  }
}

/** Asserts that none of the unexpected strings appear in the rendered markup. */
export function expectMissing(html, values, context) {
  const list = Array.isArray(values) ? values : [values];
  for (const value of list) {
    expect(html, context ? `${context}: ${value}` : undefined).not.toContain(value);
  }
}

/** Extracts a balanced `@media (query) { ... }` block from CSS text. */
export function mediaBlock(css, query) {
  const start = css.indexOf(`@media (${query})`);
  if (start === -1) return "";
  let depth = 0;
  for (let i = css.indexOf("{", start); i < css.length; i++) {
    if (css[i] === "{") depth++;
    if (css[i] === "}") {
      depth--;
      if (depth === 0) return css.slice(start, i + 1);
    }
  }
  return "";
}
