import { describe, it, expect, vi } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("@/lib/ui", async () => (await import("@/test/publicPageTestUtils")).libUiMock());
vi.mock("next/navigation", async () => (await import("@/test/publicPageTestUtils")).navigationMock({ pathname: true }));
vi.mock("@/lib/api", () => ({
  loginUrl: () => "/api/auth/upstox/login",
  registerEmail: vi.fn(),
  loginEmail: vi.fn(),
  loginGoogle: vi.fn(),
  getGoogleState: vi.fn(),
  resendVerification: vi.fn(),
  requestClaim: vi.fn(),
  forgotPassword: vi.fn(),
  verifyMfa: vi.fn(),
  linkGoogle: vi.fn(),
}));
vi.mock("@/lib/session", () => ({
  captureGoogleIdTokenFromUrl: vi.fn(() => null),
  consumeGoogleLinkIntent: vi.fn(() => null),
  setGoogleLinkResult: vi.fn(),
  setPendingMfaChallenge: vi.fn(),
  consumePendingMfaChallenge: vi.fn(() => null),
  MFA_REQUIRED_EVENT: "striknova:mfa-required",
}));

import AuthModal from "./AuthModal";
import PublicFooter from "./PublicFooter";
import PublicHeader from "./PublicHeader";
import PayoffChart, { derivePayoffGeometry } from "./PayoffChart";
import WorkflowTabs from "./WorkflowTabs";
import { derivePayoff } from "./landingPayoff";
import { evidenceTrustContent } from "./EvidenceTrustContent";
import EvidenceTrustSection from "./EvidenceTrustSection";
import { STRATEGY_SCENARIO } from "./landingScenarios";
import HomePage from "@/app/(public)/page";
import { metadata as publicMetadata } from "@/app/(public)/layout";
import { metadata as featuresMetadata } from "@/app/(public)/features/page";
import { metadata as aboutMetadata } from "@/app/(public)/about/page";
import { metadata as howItWorksMetadata } from "@/app/(public)/how-it-works/page";
import { metadata as marketIntelligenceMetadata } from "@/app/(public)/market-intelligence/page";
import { metadata as paperTradingMetadata } from "@/app/(public)/paper-trading/page";
import { metadata as strategyLabMetadata } from "@/app/(public)/strategy-lab/page";

const STRATEGY_STEPS = [
  { id: "market", number: "01", label: "MARKET VIEW", sublabel: "Understand the environment" },
  { id: "strategy", number: "02", label: "STRATEGY", sublabel: "Choose the structure" },
  { id: "payoff", number: "03", label: "PAYOFF", sublabel: "See how it behaves" },
  { id: "risk", number: "04", label: "RISK", sublabel: "Know the boundaries" },
];

const render = (Component, props) => renderToStaticMarkup(React.createElement(Component, props));

const CUSTOM_SCENARIO = {
  ...STRATEGY_SCENARIO,
  spot: "20,000",
  strategy: {
    ...STRATEGY_SCENARIO.strategy,
    name: "Bear Put Spread",
    legs: [
      { action: "BUY", strike: "19,900", type: "PE" },
      { action: "SELL", strike: "19,700", type: "PE" },
    ],
    debit: "-20 pts",
    width: "200",
    maxProfit: "+80 pts",
    maxLoss: "-20 pts",
    breakeven: "19,880",
    rewardRisk: "4 : 1",
  },
};

describe("Landing previews — scenario consistency (Workstream 1)", () => {
  it("derives every payoff value from the canonical STRATEGY_SCENARIO", () => {
    const { strategy } = STRATEGY_SCENARIO;
    const [longLeg, shortLeg] = strategy.legs;
    const payoff = derivePayoff();

    expect(payoff.longLeg).toBe(longLeg);
    expect(payoff.shortLeg).toBe(shortLeg);
    expect(payoff.maxProfitPoints).toBe(strategy.maxProfit.replace(" pts", ""));
    expect(payoff.maxLossPoints).toBe(strategy.maxLoss.replace(" pts", ""));
    expect(payoff.maxProfitAbs).toBe(55);
    expect(payoff.maxLossAbs).toBe(45);
    expect(payoff.debitPoints).toBe(45);
    expect(payoff.axisMax).toBe(
      (Number(shortLeg.strike.replace(/,/g, "")) + parseInt(strategy.width, 10)).toLocaleString("en-IN")
    );
    expect(payoff.riskRewardInverse).toBe("1 : 1.22");
    expect(payoff.belowStrikeLabel).toBe(`Below ${longLeg.strike}`);
    expect(payoff.rangeLabel).toBe(`${longLeg.strike} → ${shortLeg.strike}`);
    expect(payoff.aboveStrikeLabel).toBe(`Above ${shortLeg.strike}`);
    expect(payoff.ariaLabel).toContain("negative 45 points");
    expect(payoff.ariaLabel).toContain("positive 55 points");
  });

  it("derives different numbers when a different scenario is supplied", () => {
    const payoff = derivePayoff(CUSTOM_SCENARIO);

    expect(payoff.strategy.name).toBe("Bear Put Spread");
    expect(payoff.longLeg.strike).toBe("19,900");
    expect(payoff.shortLeg.strike).toBe("19,700");
    expect(payoff.maxProfitAbs).toBe(80);
    expect(payoff.maxLossAbs).toBe(20);
    expect(payoff.debitPoints).toBe(20);
    expect(payoff.axisMax).toBe("19,900");
    expect(payoff.riskRewardInverse).toBe("1 : 4");
    expect(payoff.belowStrikeLabel).toBe("Below 19,900");
    expect(payoff.aboveStrikeLabel).toBe("Above 19,700");
    expect(payoff.ariaLabel).toContain("bear put spread");
  });

  it("PayoffChart renders scenario values with no stale canonical numbers", () => {
    const html = render(PayoffChart, { scenario: CUSTOM_SCENARIO });

    expect(html).toContain("MAX LOSS");
    expect(html).toContain("-20");
    expect(html).toContain("+80");
    expect(html).toContain("BREAKEVEN 19,880");
    expect(html).toContain("SPOT 20,000");
    expect(html).toContain("SHORT 19,700");
    expect(html).toContain("19,900");
    expect(html).not.toContain("25,450");
    expect(html).not.toContain("25,495");
    expect(html).not.toContain("+55");
  });

  it("derives PayoffChart geometry from the supplied scenario payoff values", () => {
    const canonical = derivePayoffGeometry(derivePayoff());
    const custom = derivePayoffGeometry(derivePayoff(CUSTOM_SCENARIO));
    const customHtml = render(PayoffChart, { scenario: CUSTOM_SCENARIO });

    // Canonical bull call spread: losses sit on the left, profits on the right,
    // and the breakeven line matches the derived zero crossing.
    expect(canonical.isBull).toBe(true);
    expect(canonical.longX).toBeLessThan(canonical.zeroX);
    expect(canonical.zeroX).toBeLessThan(canonical.shortX);
    expect(canonical.zeroX).toBe(canonical.breakevenX);
    expect(canonical.lossStroke.startsWith("M48 170")).toBe(true);
    expect(canonical.profitStroke.endsWith("L590 70")).toBe(true);
    expect(canonical.spotY).toBeGreaterThan(70);
    expect(canonical.spotY).toBeLessThan(170);

    // Custom bear put spread: the mirror-image payoff shape, with strikes,
    // zero crossing and paths that differ from the canonical chart.
    expect(custom.isBull).toBe(false);
    expect(custom.shortX).toBeLessThan(custom.zeroX);
    expect(custom.zeroX).toBeLessThan(custom.longX);
    expect(custom.profitStroke.startsWith("M48 70")).toBe(true);
    expect(custom.lossStroke.endsWith("L590 170")).toBe(true);
    expect(custom.lossStroke).not.toBe(canonical.lossStroke);
    expect(custom.profitStroke).not.toBe(canonical.profitStroke);
    expect(customHtml).toContain(`d="${custom.lossStroke}"`);
    expect(customHtml).toContain(`d="${custom.profitStroke}"`);
    expect(customHtml).not.toContain(`d="${canonical.lossStroke}"`);
    expect(customHtml).not.toContain(`d="${canonical.profitStroke}"`);
    expect(customHtml).not.toContain("M48 170 L160 170 L286 125");
    expect(customHtml).not.toContain("M286 125 L440 70 L590 70");
    expect(customHtml).not.toContain("25,495");
    expect(customHtml).not.toContain("25,500");
  });

  it("homepage Risk First and workflow PAYOFF share the same derived chart and aria copy", () => {
    const payoff = derivePayoff();
    const geometry = derivePayoffGeometry(payoff);
    const home = render(HomePage);
    const payoffPanel = render(WorkflowTabs, {
      steps: STRATEGY_STEPS,
      defaultStep: "payoff",
      ariaLabel: "Strategy Lab",
    });

    for (const html of [home, payoffPanel]) {
      expect(html).toContain(`aria-label="${payoff.ariaLabel}"`);
      expect(html).toContain(`d="${geometry.lossStroke}"`);
      expect(html).toContain(`d="${geometry.profitStroke}"`);
      expect(html).toContain("MAX PROFIT · CAPPED");
    }

    expect(home).toContain(`Below ${payoff.longLeg.strike}`);
    expect(home).toContain(`Above ${payoff.shortLeg.strike}`);
    expect(home).toContain(`${payoff.longLeg.strike} → ${payoff.shortLeg.strike}`);
    expect(home).toContain(`The initial ${payoff.debitPoints}-point debit`);
    expect(home).toContain(`The short ${payoff.shortLeg.strike} call caps the payoff at ${payoff.maxProfitAbs} points`);
  });

  it("homepage hero contains an explicit Create Account button wired through the hero", () => {
    const html = render(HomePage);
    const heroEnd = html.indexOf("</header>");
    const hero = html.slice(0, heroEnd);

    expect(hero).toContain('data-testid="hero-create-account"');
    expect(hero).toContain("Create Account");
    expect(hero).toMatch(/<button[^>]*type="button"[^>]*data-testid="hero-create-account"|data-testid="hero-create-account"[^>]*type="button"/);
  });
});

describe("Landing copy — purpose, glossary and paper-only clarity (Workstream 7)", () => {
  it("explains GEX, Gamma Flip, PCR, Greeks and Implied Volatility in plain language", () => {
    const terms = evidenceTrustContent.glossary.map((item) => item.term);
    expect(terms).toEqual(["GEX", "Gamma Flip", "PCR", "Greeks", "Implied Volatility (IV)"]);
    for (const item of evidenceTrustContent.glossary) {
      expect(item.expansion.length).toBeGreaterThan(3);
      expect(item.body.length).toBeGreaterThan(40);
    }
    const byTerm = Object.fromEntries(evidenceTrustContent.glossary.map((g) => [g.term, g]));
    expect(byTerm["GEX"].body).toContain("model estimate");
    expect(byTerm["Gamma Flip"].body).toContain("not a price forecast");
    expect(byTerm["PCR"].body).toContain("Put open interest divided by call open interest");
    expect(byTerm["Greeks"].body).toContain("Delta");
    expect(byTerm["Greeks"].body).toContain("Theta");
    expect(byTerm["Implied Volatility (IV)"].body).toContain("annualised percentage");
  });

  it("publishes product purpose and paper-trading FAQs that answer live-data, real-order and forecast questions", () => {
    const questions = evidenceTrustContent.faqs.map((f) => f.question).join("\n");
    expect(questions).toContain("What is StrikeNova?");
    expect(questions).toContain("live");
    expect(questions).toContain("real broker orders");
    expect(questions).toContain("forecast");

    const answers = evidenceTrustContent.faqs.map((f) => f.answer).join("\n");
    expect(answers).toContain("fictional and illustrative");
    expect(answers).toContain("paper-only");
    expect(answers).toContain("no real broker orders are placed");
    expect(answers).toContain("NSE and BSE index options");
    expect(answers).toContain("not investment advice");
  });

  it("renders the glossary and FAQ on the landing page", () => {
    const html = render(EvidenceTrustSection);
    expect(html).toContain('data-testid="options-glossary"');
    expect(html).toContain('data-testid="landing-faq"');
    for (const item of evidenceTrustContent.glossary) {
      expect(html).toContain(item.term);
      expect(html).toContain(item.expansion);
    }
    for (const faq of evidenceTrustContent.faqs) {
      expect(html).toContain(faq.question);
    }
  });

  it("does not contain guaranteed-return, predictive or live-trading claims", () => {
    const home = render(HomePage);
    const content = JSON.stringify(evidenceTrustContent);
    const lower = `${home}\n${content}`.toLowerCase();

    for (const prohibited of [
      "guaranteed returns",
      "guaranteed accuracy",
      "guaranteed profit",
      "risk-free",
      "live trading",
      "predict the market",
      "guaranteed outcome",
    ]) {
      expect(lower, `unexpected claim: ${prohibited}`).not.toContain(prohibited);
    }
    expect(home).toContain("paper-only");
    expect(home).toContain("illustrative");
  });
});

describe("Auth modal — verified security wording and legal trust (Workstreams 3 & 6)", () => {
  const modalHtml = render(AuthModal, { open: true, onClose: vi.fn(), onAuth: vi.fn() });

  it("states salted scrypt password hashing (legacy PBKDF2 upgraded) and encrypted-at-rest broker credentials/tokens", () => {
    expect(modalHtml).toContain("salted scrypt hashes");
    expect(modalHtml).toContain("legacy PBKDF2-HMAC-SHA256 hashes are");
    expect(modalHtml).toContain("Broker credentials and tokens are encrypted at rest with server-side keys");
  });

  it("removes unsupported security, sharing, Terms and Privacy claims", () => {
    const lower = modalHtml.toLowerCase();
    for (const unsupported of [
      "never shared",
      "terms of service",
      "privacy policy",
      "cookie policy",
      "military-grade",
      "bank-level",
      "end-to-end encrypted",
      "aes-256",
      "credentials are encrypted",
    ]) {
      expect(lower, `unsupported wording: ${unsupported}`).not.toContain(unsupported);
    }
  });

  it("has no dead legal/support links or placeholder hrefs in public chrome", () => {
    const footer = render(PublicFooter);
    const header = render(PublicHeader);
    for (const html of [modalHtml, footer, header]) {
      expect(html).not.toContain('href="#"');
      expect(html).not.toContain('href=""');
      expect(html.toLowerCase()).not.toContain("terms of service");
      expect(html.toLowerCase()).not.toContain("privacy policy");
    }
  });
});

describe("Public SEO metadata (Workstream 5)", () => {
  it("uses explicit StrikeNova title, description, Open Graph and Twitter fields", () => {
    expect(publicMetadata.title.absolute).toContain("StrikeNova");
    expect(publicMetadata.title.absolute).not.toContain("Options Dashboard");
    expect(publicMetadata.title.template).toBe("%s | StrikeNova");
    expect(publicMetadata.applicationName).toBe("StrikeNova");
    expect(publicMetadata.description).toContain("paper-only");
    expect(publicMetadata.description).toContain("illustrative");
    expect(publicMetadata.description).toContain("GEX");
    expect(publicMetadata.description).toContain("implied volatility");

    expect(publicMetadata.openGraph.type).toBe("website");
    expect(publicMetadata.openGraph.siteName).toBe("StrikeNova");
    expect(publicMetadata.openGraph.title).toBe(publicMetadata.title.absolute);
    expect(publicMetadata.openGraph.description).toBe(publicMetadata.description);

    expect(publicMetadata.twitter.card).toBe("summary");
    expect(publicMetadata.twitter.title).toBe(publicMetadata.title.absolute);
    expect(publicMetadata.twitter.description).toBe(publicMetadata.description);
  });

  it("does not invent a canonical domain, OG image or absolute URL without owner approval", () => {
    expect(publicMetadata.metadataBase).toBeUndefined();
    expect(publicMetadata.alternates).toBeUndefined();
    expect(publicMetadata.openGraph.images).toBeUndefined();
    expect(publicMetadata.twitter.images).toBeUndefined();
    const serialized = JSON.stringify(publicMetadata);
    expect(serialized).not.toMatch(/https?:\/\//);
    expect(serialized).not.toContain("vercel.app");
  });

  it("child page titles avoid duplicating the StrikeNova template suffix", () => {
    const childMetadata = [
      featuresMetadata,
      aboutMetadata,
      howItWorksMetadata,
      marketIntelligenceMetadata,
      paperTradingMetadata,
      strategyLabMetadata,
    ];
    for (const meta of childMetadata) {
      expect(typeof meta.title).toBe("string");
      expect(meta.title).not.toContain("StrikeNova");
      expect(meta.description.length).toBeGreaterThan(40);
      expect(meta.description.toLowerCase()).not.toContain("guaranteed");
      expect(meta.description.toLowerCase()).not.toContain("live trading");
    }
    expect(paperTradingMetadata.description).toContain("paper-only");
    expect(paperTradingMetadata.description).toContain("no real broker orders");
  });

  it("gives every public child route page-specific Open Graph and Twitter metadata", () => {
    const childRoutes = [
      ["/features", featuresMetadata],
      ["/about", aboutMetadata],
      ["/how-it-works", howItWorksMetadata],
      ["/market-intelligence", marketIntelligenceMetadata],
      ["/paper-trading", paperTradingMetadata],
      ["/strategy-lab", strategyLabMetadata],
    ];

    for (const [route, meta] of childRoutes) {
      expect(meta.openGraph, route).toBeTruthy();
      expect(meta.openGraph.type, route).toBe("website");
      expect(meta.openGraph.siteName, route).toBe("StrikeNova");
      expect(meta.openGraph.locale, route).toBe("en_IN");
      expect(meta.openGraph.title, route).toBe(meta.title);
      expect(meta.openGraph.description, route).toBe(meta.description);

      expect(meta.twitter, route).toBeTruthy();
      expect(meta.twitter.card, route).toBe("summary");
      expect(meta.twitter.title, route).toBe(meta.title);
      expect(meta.twitter.description, route).toBe(meta.description);

      expect(meta.openGraph.images, route).toBeUndefined();
      expect(meta.twitter.images, route).toBeUndefined();
      expect(meta.alternates, route).toBeUndefined();
      expect(meta.metadataBase, route).toBeUndefined();

      const serialized = JSON.stringify(meta);
      expect(serialized, route).not.toMatch(/https?:\/\//);
      expect(serialized, route).not.toContain("vercel.app");

      expect(meta.openGraph.title, route).not.toBe(publicMetadata.openGraph.title);
      expect(meta.openGraph.description, route).not.toBe(publicMetadata.openGraph.description);
      expect(meta.twitter.title, route).not.toBe(publicMetadata.twitter.title);
      expect(meta.twitter.description, route).not.toBe(publicMetadata.twitter.description);
    }
  });

  it("resolves homepage and child metadata without inheriting homepage preview copy", () => {
    // Next.js merges metadata from the layout segment and page segment at the
    // top level, so a page's openGraph/twitter object replaces the layout's.
    const resolvedHome = { ...publicMetadata };
    expect(resolvedHome.title.absolute).toBe("StrikeNova — Options Intelligence & Paper Trading");
    expect(resolvedHome.openGraph.title).toBe(resolvedHome.title.absolute);
    expect(resolvedHome.twitter.title).toBe(resolvedHome.title.absolute);
    expect(resolvedHome.openGraph.description).toBe(resolvedHome.description);
    expect(resolvedHome.twitter.description).toBe(resolvedHome.description);

    const childRoutes = [
      ["/features", featuresMetadata, "Features | StrikeNova"],
      ["/about", aboutMetadata, `${aboutMetadata.title} | StrikeNova`],
      ["/how-it-works", howItWorksMetadata, "How It Works | StrikeNova"],
      ["/market-intelligence", marketIntelligenceMetadata, "Market Intelligence | StrikeNova"],
      ["/paper-trading", paperTradingMetadata, "Paper Trading | StrikeNova"],
      ["/strategy-lab", strategyLabMetadata, "Strategy Lab | StrikeNova"],
    ];

    for (const [route, pageMetadata, expectedTitle] of childRoutes) {
      const resolved = { ...publicMetadata, ...pageMetadata };
      expect(`${resolved.title} | StrikeNova`, route).toBe(expectedTitle);
      expect(resolved.description, route).toBe(pageMetadata.description);
      expect(resolved.openGraph.title, route).toBe(pageMetadata.title);
      expect(resolved.openGraph.description, route).toBe(pageMetadata.description);
      expect(resolved.twitter.title, route).toBe(pageMetadata.title);
      expect(resolved.twitter.description, route).toBe(pageMetadata.description);
      expect(resolved.openGraph.title, route).not.toBe(publicMetadata.openGraph.title);
      expect(resolved.twitter.description, route).not.toBe(publicMetadata.twitter.description);
    }
  });
});
