import { describe, it, expect, vi, afterEach } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

afterEach(() => {
  delete process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID;
  vi.resetModules();
});

function renderModal(AuthModal) {
  return renderToStaticMarkup(
    React.createElement(AuthModal, { open: true, onClose: () => {}, onAuth: () => {} })
  );
}

describe("AuthModal — Google client id configuration", () => {
  it("shows the not-configured fallback when NEXT_PUBLIC_GOOGLE_CLIENT_ID is missing", async () => {
    delete process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID;
    vi.resetModules();
    const { default: AuthModal } = await import("./AuthModal");
    const html = renderModal(AuthModal);

    expect(html).toContain('data-testid="auth-google-btn"');
    expect(html).toContain("Google Sign-In not configured");
    expect(html).not.toContain("Continue with Google");
  });

  it("renders the connected Google button (no stale waking status) when configured", async () => {
    process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID = "test-client-id.apps.googleusercontent.com";
    vi.resetModules();
    const { default: AuthModal } = await import("./AuthModal");
    const html = renderModal(AuthModal);

    expect(html).toContain('data-testid="auth-google-btn"');
    expect(html).toContain("Continue with Google");
    expect(html).not.toContain("Google Sign-In not configured");
    // Waking status only appears once a click hits a not-yet-ready backend.
    expect(html).not.toContain("Waking the staging server");
    expect(html).not.toContain('data-testid="auth-waking"');
  });
});
