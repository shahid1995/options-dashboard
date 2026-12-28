import { describe, it, expect, vi } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("@/lib/ui", async () => (await import("@/test/publicPageTestUtils")).libUiMock());
vi.mock("next/navigation", async () => (await import("@/test/publicPageTestUtils")).navigationMock({ pathname: true }));
vi.mock("@/components/public/AuthModalContext", async () => (await import("@/test/publicPageTestUtils")).authModalMock());

vi.mock("@/lib/session", () => ({
  captureGoogleIdTokenFromUrl: () => null,
  consumeGoogleLinkIntent: () => null,
  setGoogleLinkResult: () => {},
  setPendingMfaChallenge: () => {},
  consumePendingMfaChallenge: () => null,
  MFA_REQUIRED_EVENT: "striknova:mfa-required",
}));

vi.mock("@/lib/api", () => ({
  loginGoogle: () => Promise.resolve({}),
  linkGoogle: () => Promise.resolve({}),
}));

import PublicLayout from "./PublicLayout";

describe("PublicLayout — P7 Accessibility Tests", () => {
  const renderLayout = () =>
    renderToStaticMarkup(
      React.createElement(PublicLayout, null, React.createElement("div", { "data-testid": "content" }, "Test content"))
    );

  it("contains main landmark", () => {
    const html = renderLayout();
    expect(html).toContain("<main");
  });

  it("contains navigation landmark", () => {
    const html = renderLayout();
    expect(html).toContain("<nav");
  });

  it("contains footer landmark", () => {
    const html = renderLayout();
    expect(html).toContain("<footer");
  });

  it("contains PublicHeader with StrikeNova branding", () => {
    const html = renderLayout();
    expect(html).toContain("STRIKENOVA");
  });

  it("contains PublicFooter with StrikeNova branding", () => {
    const html = renderLayout();
    // Footer appears twice (once in header dropdown area, once in footer)
    const count = (html.match(/STRIKENOVA/g) || []).length;
    expect(count).toBeGreaterThanOrEqual(2);
  });
});
