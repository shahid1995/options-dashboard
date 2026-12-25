import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { vi } from "vitest";

/**
 * Shared helpers for the public landing-page test files.
 *
 * `vi.mock()` calls are hoisted above imports, so a test file cannot reference
 * an imported factory directly. Load these factories with a dynamic import
 * inside the mock factory instead:
 *
 *   vi.mock("@/lib/ui", async () => (await import("@/test/publicPageTestUtils")).libUiMock());
 */

/**
 * Async mock for "@/lib/ui". Spreads the production module (real `C`, `SYMBOLS`,
 * `LOT_SIZES`, `fmtIN`) and only overrides `useIsMobile` so components render
 * the desktop layout.
 */
export async function libUiMock() {
  const actual = await vi.importActual("@/lib/ui");
  return {
    ...actual,
    useIsMobile: () => false,
  };
}

/** Mock for "next/navigation". `pathname: true` adds the `usePathname` export. */
export function navigationMock({ pathname = false } = {}) {
  return {
    ...(pathname ? { usePathname: () => "/" } : {}),
    useRouter: () => ({ push: () => {}, replace: () => {}, prefetch: () => {} }),
    useSearchParams: () => ({ get: () => null }),
  };
}

/** Mock for "@/components/public/AuthModalContext" with a no-op `open()`. */
export function authModalMock() {
  return {
    default: function AuthModalProvider({ children }) {
      return React.createElement(React.Fragment, null, children);
    },
    useAuthModal: () => ({ open: () => {} }),
  };
}

/** Server-renders a React component to static markup. */
export function renderPublic(Component, props) {
  return renderToStaticMarkup(React.createElement(Component, props));
}

/** Returns every expected string that is absent from the markup. */
export function missingFrom(html, values) {
  const list = Array.isArray(values) ? values : [values];
  return list.filter((value) => !html.includes(value));
}

/** Returns every unexpected string that is present in the markup. */
export function presentFrom(html, values) {
  const list = Array.isArray(values) ? values : [values];
  return list.filter((value) => html.includes(value));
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
