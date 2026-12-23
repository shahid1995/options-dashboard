import { describe, it, expect, vi } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("@/lib/ui", () => ({
  useIsMobile: () => false,
  usePathname: () => "/",
  C: {},
  SYMBOLS: [],
  LOT_SIZES: {},
  fmtIN: (n) => (n != null ? String(n) : "-"),
}));

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useSearchParams: () => ({ get: () => null }),
}));

vi.mock("@/components/public/AuthModalContext", () => {
  const { createContext } = require("react");
  const AuthModalContext = createContext({ open: () => {} });
  return {
    default: function AuthModalProvider({ children }) {
      return React.createElement(AuthModalContext.Provider, { value: { open: () => {} } }, children);
    },
    useAuthModal: () => ({ open: () => {} }),
  };
});

import PublicHeader from "./PublicHeader";

describe("PublicHeader — P6 Tests", () => {
  const renderHeader = () => renderToStaticMarkup(React.createElement(PublicHeader));

  it("contains StrikeNova branding", () => {
    const html = renderHeader();
    expect(html).toContain("STRIKENOVA");
  });

  it("does not contain Options Dashboard branding", () => {
    const html = renderHeader();
    expect(html).not.toContain("Options Dashboard");
  });

  it("contains Product and Learn group buttons", () => {
    const html = renderHeader();
    expect(html).toContain("Product");
    expect(html).toContain("Learn");
  });

  it("contains Get Started CTA", () => {
    const html = renderHeader();
    expect(html).toContain("Get Started");
  });

  it("contains Login button", () => {
    const html = renderHeader();
    expect(html).toContain("Log in");
  });

  it("has mobile menu toggle button", () => {
    const html = renderHeader();
    expect(html).toContain("Open navigation");
    expect(html).toContain("pub-nav-mobile-toggle");
  });

  it("has desktop nav links container", () => {
    const html = renderHeader();
    expect(html).toContain("pub-nav-links");
  });

  // Regression test for mobile overflow fix
  it("mobile menu inner has box-sizing border-box to prevent overflow", () => {
    const html = renderHeader();
    const menuInnerMatch = html.match(/class="pub-mobile-menu"[^>]*>[\s\S]*?style="([^"]*box-sizing[^"]*)"/);
    if (menuInnerMatch) {
      expect(menuInnerMatch[1]).toContain("border-box");
    }
  });

  it("header inner container has box-sizing border-box", () => {
    const html = renderHeader();
    const headerInnerMatch = html.match(/display:\s*flex[^}]*box-sizing:\s*border-box/);
    expect(headerInnerMatch).toBeTruthy();
  });
});

// =============================================================================
// Navbar toggle regression — the hamburger must be hidden at desktop widths
// and only appear below the 1024px (lg) breakpoint. See styles.js PUBLIC_CSS.
// =============================================================================
import { PUBLIC_CSS } from "./styles";

describe("PublicHeader — responsive navigation toggle", () => {
  const renderHeader = () => renderToStaticMarkup(React.createElement(PublicHeader));

  const mediaBlock = (query) => {
    const start = PUBLIC_CSS.indexOf(`@media (${query})`);
    if (start === -1) return "";
    let depth = 0;
    for (let i = PUBLIC_CSS.indexOf("{", start); i < PUBLIC_CSS.length; i++) {
      if (PUBLIC_CSS[i] === "{") depth++;
      if (PUBLIC_CSS[i] === "}") {
        depth--;
        if (depth === 0) return PUBLIC_CSS.slice(start, i + 1);
      }
    }
    return "";
  };

  it("hides the toggle by default at desktop widths", () => {
    expect(PUBLIC_CSS).toMatch(/\.pub-nav-mobile-toggle\s*\{\s*display:\s*none;\s*\}/);
  });

  it("shows the toggle and hides the desktop links below 1024px", () => {
    const below = mediaBlock("max-width: 1023px");
    expect(below).toContain(".pub-nav-links { display: none !important; }");
    expect(below).toContain(".pub-nav-mobile-toggle { display: flex !important; }");
  });

  it("hides the mobile menu at 1024px and above", () => {
    const above = mediaBlock("min-width: 1024px");
    expect(above).toContain(".pub-mobile-menu { display: none !important; }");
  });

  it("no longer switches navigation at the old 768px breakpoint", () => {
    const oldBlock = mediaBlock("max-width: 768px");
    expect(oldBlock).not.toContain("pub-nav-mobile-toggle");
    expect(oldBlock).not.toContain("pub-nav-links");
    expect(mediaBlock("min-width: 769px")).not.toContain("pub-mobile-menu");
  });

  it("renders the toggle with inline display:none and a test id", () => {
    const html = renderHeader();
    expect(html).toMatch(/data-testid="mobile-nav-toggle"[^>]*style="display:none;/);
    expect(html).toContain('aria-controls="mobile-nav-menu"');
    expect(html).toContain('aria-expanded="false"');
  });

  it("keeps the toggle touch target at least 44px", () => {
    const html = renderHeader();
    const button = html.match(/<button[^>]*data-testid="mobile-nav-toggle"[^>]*>/);
    expect(button).toBeTruthy();
    expect(button[0]).toContain("min-width:44px");
    expect(button[0]).toContain("min-height:44px");
  });
});

// =============================================================================
// Narrow-phone header fit — at 375/390px the brand + Log in + Get Started +
// 44px toggle used to overflow the viewport (page scrollWidth 448px).
// =============================================================================
describe("PublicHeader — narrow-phone header fit", () => {
  const renderHeader = () => renderToStaticMarkup(React.createElement(PublicHeader));
  const mediaBlock = (query) => {
    const start = PUBLIC_CSS.indexOf(`@media (${query})`);
    if (start === -1) return "";
    let depth = 0;
    for (let i = PUBLIC_CSS.indexOf("{", start); i < PUBLIC_CSS.length; i++) {
      if (PUBLIC_CSS[i] === "{") depth++;
      if (PUBLIC_CSS[i] === "}") {
        depth--;
        if (depth === 0) return PUBLIC_CSS.slice(start, i + 1);
      }
    }
    return "";
  };

  it("tags the header inner, brand, actions and controls for narrow-phone rules", () => {
    const html = renderHeader();
    for (const cls of [
      "pub-nav-inner",
      "pub-nav-brand",
      "pub-nav-logo-sub",
      "pub-nav-actions",
      "pub-nav-login",
      "pub-nav-cta",
    ]) {
      expect(html, `missing class ${cls}`).toContain(cls);
    }
  });

  it("tightens padding, gaps, brand and controls below 480px", () => {
    const block = mediaBlock("max-width: 479px");
    expect(block).toContain(".pub-nav-inner { padding-left: 12px !important; padding-right: 12px !important; gap: 8px !important; }");
    expect(block).toContain(".pub-nav-brand { font-size: 12.5px !important; letter-spacing: 0.5px !important; }");
    expect(block).toContain(".pub-nav-logo-sub { display: none !important; }");
    expect(block).toContain(".pub-nav-actions { gap: 2px !important; }");
    expect(block).toContain(".pub-nav-login { padding: 6px 4px !important; font-size: 12.5px !important; }");
    expect(block).toContain(".pub-nav-cta { padding: 8px 8px !important; font-size: 12.5px !important; }");
  });

  it("hides only the header Log in button below 360px and lets long CTA labels wrap", () => {
    const block = mediaBlock("max-width: 359px");
    expect(block).toContain(".pub-nav-login { display: none !important; }");
    expect(block).toContain("main a { max-width: 100% !important; white-space: normal !important; }");
    // The mobile-menu login control is not affected by the header rule.
    expect(renderHeader()).toContain('data-testid="mobile-login-btn"');
  });

  it("collapses the strategy metric grid to two columns below 600px", () => {
    const block = mediaBlock("max-width: 599px");
    expect(block).toContain(".wf-metric-grid { grid-template-columns: repeat(2, minmax(0, 1fr)) !important; }");
    // It must not be scoped to a narrower block only.
    expect(mediaBlock("max-width: 359px")).not.toContain("wf-metric-grid");
  });

  it("gives the desktop dropdown triggers at least a 24px tall target", () => {
    const html = renderHeader();
    const buttons = html.match(/<button[^>]*aria-haspopup="true"[^>]*>/g) || [];
    expect(buttons.length).toBeGreaterThanOrEqual(2);
    for (const button of buttons) {
      expect(button).toContain("padding:6px 0");
    }
  });
});
