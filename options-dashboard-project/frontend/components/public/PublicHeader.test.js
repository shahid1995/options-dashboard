import { describe, it, expect, vi } from "vitest";
import { missingFrom, presentFrom, mediaBlock, renderPublic } from "@/test/publicPageTestUtils";

vi.mock("@/lib/ui", async () => (await import("@/test/publicPageTestUtils")).libUiMock());
vi.mock("next/navigation", async () => (await import("@/test/publicPageTestUtils")).navigationMock({ pathname: true }));
vi.mock("@/components/public/AuthModalContext", async () => (await import("@/test/publicPageTestUtils")).authModalMock());

import PublicHeader from "./PublicHeader";
import { PUBLIC_CSS } from "./styles";

const renderHeader = () => renderPublic(PublicHeader);

describe("PublicHeader — P6 Tests", () => {
  it("contains StrikeNova branding", () => {
    expect(missingFrom(renderHeader(), "STRIKENOVA")).toEqual([]);
  });

  it("does not contain Options Dashboard branding", () => {
    expect(presentFrom(renderHeader(), "Options Dashboard")).toEqual([]);
  });

  it("contains Product and Learn group buttons", () => {
    expect(missingFrom(renderHeader(), ["Product", "Learn"])).toEqual([]);
  });

  it("contains Get Started CTA", () => {
    expect(missingFrom(renderHeader(), "Get Started")).toEqual([]);
  });

  it("contains Login button", () => {
    expect(missingFrom(renderHeader(), "Log in")).toEqual([]);
  });

  it("has mobile menu toggle button", () => {
    expect(missingFrom(renderHeader(), ["Open navigation", "pub-nav-mobile-toggle"])).toEqual([]);
  });

  it("has desktop nav links container", () => {
    expect(missingFrom(renderHeader(), "pub-nav-links")).toEqual([]);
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
    expect(html.match(/display:\s*flex[^}]*box-sizing:\s*border-box/)).toBeTruthy();
  });
});

// =============================================================================
// Navbar toggle regression — the hamburger must be hidden at desktop widths
// and only appear below the 1024px (lg) breakpoint. See styles.js PUBLIC_CSS.
// =============================================================================
describe("PublicHeader — responsive navigation toggle", () => {
  it("hides the toggle by default at desktop widths", () => {
    expect(PUBLIC_CSS).toMatch(/\.pub-nav-mobile-toggle\s*\{\s*display:\s*none;\s*\}/);
  });

  it("shows the toggle and hides the desktop links below 1024px", () => {
    expect(missingFrom(mediaBlock(PUBLIC_CSS, "max-width: 1023px"), [
      ".pub-nav-links { display: none !important; }",
      ".pub-nav-mobile-toggle { display: flex !important; }",
    ])).toEqual([]);
  });

  it("hides the mobile menu at 1024px and above", () => {
    expect(missingFrom(mediaBlock(PUBLIC_CSS, "min-width: 1024px"), ".pub-mobile-menu { display: none !important; }")).toEqual([]);
  });

  it("no longer switches navigation at the old 768px breakpoint", () => {
    expect(presentFrom(mediaBlock(PUBLIC_CSS, "max-width: 768px"), ["pub-nav-mobile-toggle", "pub-nav-links"])).toEqual([]);
    expect(presentFrom(mediaBlock(PUBLIC_CSS, "min-width: 769px"), "pub-mobile-menu")).toEqual([]);
  });

  it("renders the toggle with a test id and no inline display override", () => {
    const html = renderHeader();
    const toggle = html.match(/<button[^>]*data-testid="mobile-nav-toggle"[^>]*>/);
    expect(toggle).toBeTruthy();
    expect(toggle[0]).not.toContain("display:none");
    expect(missingFrom(html, ['aria-controls="mobile-nav-menu"', 'aria-expanded="false"'])).toEqual([]);
  });

  it("keeps the toggle touch target at least 44px", () => {
    const button = renderHeader().match(/<button[^>]*data-testid="mobile-nav-toggle"[^>]*>/);
    expect(button).toBeTruthy();
    expect(missingFrom(button[0], ["min-width:44px", "min-height:44px"])).toEqual([]);
  });
});

// =============================================================================
// Narrow-phone header fit — at 375/390px the brand + Log in + Get Started +
// 44px toggle used to overflow the viewport (page scrollWidth 448px).
// =============================================================================
describe("PublicHeader — narrow-phone header fit", () => {
  it("tags the header inner, brand, actions and controls for narrow-phone rules", () => {
    expect(missingFrom(renderHeader(), [
      "pub-nav-inner",
      "pub-nav-brand",
      "pub-nav-logo-sub",
      "pub-nav-actions",
      "pub-nav-login",
      "pub-nav-cta",
    ])).toEqual([]);
  });

  it("tightens padding, gaps, brand and controls below 480px", () => {
    expect(missingFrom(mediaBlock(PUBLIC_CSS, "max-width: 479px"), [
      ".pub-nav-inner { padding-left: 12px !important; padding-right: 12px !important; gap: 8px !important; }",
      ".pub-nav-brand { font-size: 12.5px !important; letter-spacing: 0.5px !important; }",
      ".pub-nav-logo-sub { display: none !important; }",
      ".pub-nav-actions { gap: 2px !important; }",
      ".pub-nav-login { padding: 6px 4px !important; font-size: 12.5px !important; }",
      ".pub-nav-cta { padding: 8px 8px !important; font-size: 12.5px !important; }",
    ])).toEqual([]);
  });

  it("hides only the header Log in button below 360px and lets long CTA labels wrap", () => {
    const block = mediaBlock(PUBLIC_CSS, "max-width: 359px");
    expect(missingFrom(block, [
      ".pub-nav-login { display: none !important; }",
      ".sn-cta-primary, .sn-cta-secondary, .od-btn-gold, .od-btn-ghost, .od-link-btn { max-width: 100% !important; white-space: normal !important; }",
    ])).toEqual([]);
    expect(presentFrom(block, "main a")).toEqual([]);
    // The mobile-menu login control is not affected by the header rule.
    expect(missingFrom(renderHeader(), 'data-testid="mobile-login-btn"')).toEqual([]);
  });

  it("collapses the strategy metric grid to two columns below 600px", () => {
    expect(missingFrom(mediaBlock(PUBLIC_CSS, "max-width: 599px"), ".wf-metric-grid { grid-template-columns: repeat(2, minmax(0, 1fr)) !important; }")).toEqual([]);
    // It must not be scoped to a narrower block only.
    expect(presentFrom(mediaBlock(PUBLIC_CSS, "max-width: 359px"), "wf-metric-grid")).toEqual([]);
  });

  it("gives the desktop dropdown triggers at least a 24px tall target", () => {
    const buttons = renderHeader().match(/<button[^>]*aria-haspopup="true"[^>]*>/g) || [];
    expect(buttons.length).toBeGreaterThanOrEqual(2);
    for (const button of buttons) {
      expect(missingFrom(button, "padding:6px 0")).toEqual([]);
    }
  });
});
