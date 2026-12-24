import { describe, it, expect, vi } from "vitest";
import { missingFrom, presentFrom, renderPublic } from "@/test/publicPageTestUtils";

vi.mock("@/lib/ui", async () => (await import("@/test/publicPageTestUtils")).footerLibUiMock());
vi.mock("@/components/public/AuthModalContext", async () => (await import("@/test/publicPageTestUtils")).authModalMock());

import PublicFooter from "./PublicFooter";

const renderFooter = () => renderPublic(PublicFooter);

describe("PublicFooter — P6 Tests", () => {
  it("contains StrikeNova branding", () => {
    expect(missingFrom(renderFooter(), "STRIKENOVA")).toEqual([]);
  });

  it("does not contain Options Dashboard branding", () => {
    expect(presentFrom(renderFooter(), "Options Dashboard")).toEqual([]);
  });

  it("contains PRODUCT group with all product links", () => {
    expect(missingFrom(renderFooter(), [
      "PRODUCT",
      "Features",
      "Market Intelligence",
      "Strategy Lab",
      "Paper Trading",
    ])).toEqual([]);
  });

  it("contains LEARN group with all learning links", () => {
    expect(missingFrom(renderFooter(), ["LEARN", "How It Works", "About"])).toEqual([]);
  });

  it("contains Account group with login/get-started", () => {
    expect(missingFrom(renderFooter(), ["ACCOUNT", "Log in", "Get Started"])).toEqual([]);
  });

  it("has correct href for all navigation links", () => {
    expect(missingFrom(renderFooter(), [
      'href="/features"',
      'href="/market-intelligence"',
      'href="/strategy-lab"',
      'href="/paper-trading"',
      'href="/how-it-works"',
      'href="/about"',
    ])).toEqual([]);
  });

  it("renders the full consolidated disclaimer shared with Evidence & Trust", () => {
    expect(missingFrom(renderFooter(), [
      'data-testid="footer-disclaimer"',
      "StrikeNova is a paper-trading, analytics and educational platform.",
      "illustrative or hypothetical",
      "does not provide investment advice",
      "sourced through Upstox",
    ])).toEqual([]);
  });

  it("keeps the education / research line and NSE & BSE scope", () => {
    expect(missingFrom(renderFooter(), [
      "For education and research only",
      "NSE &amp; BSE index derivatives",
    ])).toEqual([]);
  });

  it("does not claim guaranteed returns or live trading", () => {
    expect(presentFrom(renderFooter().toLowerCase(), ["guaranteed returns", "live trading"])).toEqual([]);
  });
});
