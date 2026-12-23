import { describe, it, expect, vi } from "vitest";
import { expectContains, expectMissing, renderPublic } from "@/test/publicPageTestUtils";

vi.mock("@/lib/ui", async () => (await import("@/test/publicPageTestUtils")).footerLibUiMock());
vi.mock("@/components/public/AuthModalContext", async () => (await import("@/test/publicPageTestUtils")).authModalMock());

import PublicFooter from "./PublicFooter";

const renderFooter = () => renderPublic(PublicFooter);

describe("PublicFooter — P6 Tests", () => {
  it("contains StrikeNova branding", () => {
    expectContains(renderFooter(), "STRIKENOVA");
  });

  it("does not contain Options Dashboard branding", () => {
    expectMissing(renderFooter(), "Options Dashboard");
  });

  it("contains PRODUCT group with all product links", () => {
    expectContains(renderFooter(), [
      "PRODUCT",
      "Features",
      "Market Intelligence",
      "Strategy Lab",
      "Paper Trading",
    ]);
  });

  it("contains LEARN group with all learning links", () => {
    expectContains(renderFooter(), ["LEARN", "How It Works", "About"]);
  });

  it("contains Account group with login/get-started", () => {
    expectContains(renderFooter(), ["ACCOUNT", "Log in", "Get Started"]);
  });

  it("has correct href for all navigation links", () => {
    expectContains(renderFooter(), [
      'href="/features"',
      'href="/market-intelligence"',
      'href="/strategy-lab"',
      'href="/paper-trading"',
      'href="/how-it-works"',
      'href="/about"',
    ]);
  });

  it("renders the full consolidated disclaimer shared with Evidence & Trust", () => {
    expectContains(renderFooter(), [
      'data-testid="footer-disclaimer"',
      "StrikeNova is a paper-trading, analytics and educational platform.",
      "illustrative or hypothetical",
      "does not provide investment advice",
      "sourced through Upstox",
    ]);
  });

  it("keeps the education / research line and NSE & BSE scope", () => {
    expectContains(renderFooter(), [
      "For education and research only",
      "NSE &amp; BSE index derivatives",
    ]);
  });

  it("does not claim guaranteed returns or live trading", () => {
    expectMissing(renderFooter().toLowerCase(), ["guaranteed returns", "live trading"]);
  });
});
