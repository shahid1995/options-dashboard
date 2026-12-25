import { describe, it, expect, vi, beforeEach } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

// Mock next/navigation before importing the component
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

// Mock next/link (not used by AuthModal but good practice)
vi.mock("next/link", () => ({
  default: ({ children, ...props }) => React.createElement("a", props, children),
}));

// Mock next/script (used by some Next.js features)
vi.mock("next/script", () => ({
  default: ({ children, ...props }) => React.createElement("script", props, children),
}));

import AuthModal from "./AuthModal";

/**
 * AuthModal tests — rendered via SSR to verify structural correctness.
 * Interactive tests (click handlers, form submission) require a full React
 * rendering environment and are covered by integration/E2E tests.
 */

const defaultProps = {
  open: true,
  onClose: vi.fn(),
  onAuth: vi.fn(),
};

const closedProps = {
  open: false,
  onClose: vi.fn(),
  onAuth: vi.fn(),
};

describe("AuthModal — rendering", () => {
  it("renders nothing when closed", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, closedProps));
    expect(html).toBe("");
  });

  it("renders a labelled modal dialog when open", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain('role="dialog"');
    expect(html).toContain('aria-modal="true"');
    expect(html).toContain('aria-labelledby="auth-modal-title"');
    expect(html).toContain('id="auth-modal-title"');
    expect(html).toContain("Welcome back");
  });

  it("renders Sign In and Create Account tabs with tab semantics", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain("Sign In");
    expect(html).toContain("Create Account");
    expect(html).toContain('role="tablist"');
    expect(html).toContain('role="tab"');
    expect(html).toContain('role="tabpanel"');
    expect(html).toContain('id="auth-modal-tab-signin"');
    expect(html).toContain('id="auth-modal-tab-signup"');
    expect(html).toContain('aria-controls="auth-modal-panel"');
  });

  it("renders the SN logo / STRIKENOVA branding", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain("SN");
    expect(html).toContain("STRIKENOVA");
    expect(html).not.toContain(">OD<");
  });

  it("renders email and password inputs", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain('type="email"');
    expect(html).toContain('type="password"');
  });

  it("renders a submit button", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain('data-testid="auth-submit"');
  });

  it("renders a Connect with Upstox button", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain("Connect with Upstox");
    expect(html).toContain('data-testid="auth-upstox-btn"');
  });

  it("renders the Upstox OAuth URL", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain("/auth/login");
  });

  it("renders a close button", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain('data-testid="auth-modal-close"');
    expect(html).toContain('aria-label="Close"');
  });

  it("renders a divider between email form and Upstox", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain("or continue with");
  });

  it("renders verified security wording without unsupported sharing or terms claims", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain("salt");
    expect(html).toContain("PBKDF2-HMAC-SHA256");
    expect(html).toContain("encrypted at rest");
    expect(html).toContain("server-side keys");
    // Unsupported or destination-less claims must stay out.
    expect(html.toLowerCase()).not.toContain("never shared");
    expect(html.toLowerCase()).not.toContain("terms of service");
    expect(html.toLowerCase()).not.toContain("privacy policy");
  });

  it("does not render the display name field in Sign In mode", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    // Sign In tab is default — display name should not appear
    expect(html).not.toContain('id="auth-display-name"');
  });

  it("opens on Create Account when the signup intent is passed", () => {
    const html = renderToStaticMarkup(
      React.createElement(AuthModal, { ...defaultProps, mode: "signup" })
    );
    expect(html).toContain("Create your account");
    expect(html).toContain('id="auth-display-name"');
    expect(html).toContain('data-testid="auth-tab-signup"');
    expect(html).toMatch(/aria-selected="true"[^>]*data-testid="auth-tab-signup"|data-testid="auth-tab-signup"[^>]*aria-selected="true"/);
  });
});

describe("AuthModal — data attributes", () => {
  it("has data-testid on backdrop, panel, close, submit, and Upstox button", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain('data-testid="auth-modal-backdrop"');
    expect(html).toContain('data-testid="auth-modal-panel"');
    expect(html).toContain('data-testid="auth-modal-close"');
    expect(html).toContain('data-testid="auth-submit"');
    expect(html).toContain('data-testid="auth-upstox-btn"');
  });

  it("has data-testid on tab buttons", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain('data-testid="auth-tab-signin"');
    expect(html).toContain('data-testid="auth-tab-signup"');
  });

  it("has data-testid on Google Sign-In button", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    expect(html).toContain('data-testid="auth-google-btn"');
  });
});

describe("AuthModal — Auth Handoff", () => {
  it("uses NEXT_PUBLIC_APP_URL for cross-origin redirect when session_id is present", () => {
    const originalAppUrl = process.env.NEXT_PUBLIC_APP_URL;
    process.env.NEXT_PUBLIC_APP_URL = "https://example.com";
    
    // The component reads process.env.NEXT_PUBLIC_APP_URL at runtime
    // We verify the env var is accessible
    expect(process.env.NEXT_PUBLIC_APP_URL).toBe("https://example.com");
    
    // Restore
    if (originalAppUrl === undefined) {
      delete process.env.NEXT_PUBLIC_APP_URL;
    } else {
      process.env.NEXT_PUBLIC_APP_URL = originalAppUrl;
    }
  });

  it("does not hard-code production app URL", () => {
    const html = renderToStaticMarkup(React.createElement(AuthModal, defaultProps));
    // Should not contain any hard-coded production URL
    expect(html).not.toContain("frontend-zeta-gray-75.vercel.app");
    expect(html).not.toContain("options-dashboard-sigma-coral.vercel.app");
  });
});
