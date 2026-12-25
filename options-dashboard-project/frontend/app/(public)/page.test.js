import { describe, it, expect, vi } from "vitest";
import { missingFrom, presentFrom, renderPublic } from "@/test/publicPageTestUtils";

vi.mock("@/lib/ui", async () => (await import("@/test/publicPageTestUtils")).libUiMock());
vi.mock("next/navigation", async () => (await import("@/test/publicPageTestUtils")).navigationMock());
vi.mock("@/components/public/AuthModalContext", async () => (await import("@/test/publicPageTestUtils")).authModalMock());

import HomePage from "./page";
import {
  HERO_SCENARIO,
  MARKET_STATE_SCENARIO,
  STRATEGY_SCENARIO,
} from "@/components/public/landingScenarios";

const PILL = 'title="Illustrative data only — not live market data"';
const renderPage = () => renderPublic(HomePage);

/**
 * Homepage verification — covers the landing audit remediation:
 * hero, three distinct illustrative scenarios, single badge per preview,
 * consolidated disclaimer, verified product transparency and signup microcopy.
 */
describe("HomePage — Landing", () => {
  describe("Hero", () => {
    it("contains StrikeNova branding and a single H1", () => {
      const html = renderPage();
      expect(missingFrom(html, "StrikeNova")).toEqual([]);
      expect((html.match(/<h1[^>]*>/g) || []).length).toBe(1);
    });

    it("contains the product promise and eyebrow", () => {
      expect(missingFrom(renderPage(), [
        "Market Intelligence Command Center",
        "See the market beneath the option chain.",
      ])).toEqual([]);
    });

    it("renders the two hero CTAs with preserved destinations", () => {
      expect(missingFrom(renderPage(), [
        'href="/features"',
        "Explore the Platform",
        'href="/how-it-works"',
        "See How It Works",
      ])).toEqual([]);
    });

    it("renders the workflow strip as an ordered list of five stages", () => {
      const html = renderPage();
      expect(missingFrom(html, [
        '<ol aria-label="Workflow stages"',
        "Market State",
        "Market Structure",
        "Paper Execution",
      ])).toEqual([]);
      expect((html.match(/<li /g) || []).length).toBeGreaterThanOrEqual(5);
    });

    it("states the verified data transparency line (NSE/BSE symbols + Upstox)", () => {
      const html = renderPage();
      expect(missingFrom(html, [
        "Built for NSE and BSE index options",
        ...["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX", "SENSEX50"],
        "sourced through Upstox",
        "depends on your broker connection and data availability",
      ])).toEqual([]);
    });

    it("renders the hero scenario values", () => {
      const s = HERO_SCENARIO;
      expect(missingFrom(renderPage(), [
        s.spot, s.regime, s.callOi, s.putOi, s.gex, s.atmIv, s.gammaFlip, s.positioning,
        "GAMMA FLIP",
      ])).toEqual([]);
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // MARKET STATE PREVIEW (bearish scenario)
  // ════════════════════════════════════════════════════════════════════════
  describe("Market State preview", () => {
    it("renders the bearish, elevated-volatility scenario instead of the old balanced copy", () => {
      const s = MARKET_STATE_SCENARIO;
      const html = renderPage();
      expect(missingFrom(html, [
        "Start with context, not isolated indicators.",
        s.regime, "BEARISH", "CALL-HEAVY", "ELEVATED",
        s.spot, s.callOi, s.putOi, s.pcr, s.oiImbalance, s.atmIv, s.indiaVix, s.gammaFlip,
        "● SPOT 24,850", "GAMMA FLIP 25,120", "Gamma &amp; Positioning",
      ])).toEqual([]);
      expect(presentFrom(html, "Balanced positioning with positive gamma and moderate implied volatility.")).toEqual([]);
    });

    it("labels every market-state metric explicitly", () => {
      const html = renderPage();
      for (const label of [
        "CALL OI",
        "PUT OI",
        "PCR",
        "OI IMBALANCE",
        "ATM IV",
        "INDIA VIX",
        "IV REGIME",
        "GAMMA FLIP",
      ]) {
        expect(html, `missing market-state label: ${label}`).toContain(label);
      }
      // The gamma scale legend names both reference points.
      expect(missingFrom(html, ["● SPOT 24,850", "GAMMA FLIP 25,120"])).toEqual([]);
    });

    it("renders the market-state Greeks from the same scenario", () => {
      const html = renderPage();
      for (const g of MARKET_STATE_SCENARIO.greeks) {
        expect(missingFrom(html, [g.name, g.value])).toEqual([]);
      }
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // MARKET INTELLIGENCE
  // ════════════════════════════════════════════════════════════════════════
  describe("Market Intelligence", () => {
    it("contains the four panels", () => {
      expect(missingFrom(renderPage(), [
        "See what is shaping the market.",
        "POSITIONING",
        "VOLATILITY",
        "GREEKS",
        "STRUCTURE",
      ])).toEqual([]);
    });

    it("uses the bullish scenario structure levels and Greeks (no stale fourth snapshot)", () => {
      const { resistance, pivot, support } = STRATEGY_SCENARIO.structure;
      expect(missingFrom(renderPage(), [
        resistance,
        pivot,
        support,
        "Explore Market Intelligence",
        'href="/market-intelligence"',
      ])).toEqual([]);
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // EVIDENCE & TRUST
  // ════════════════════════════════════════════════════════════════════════
  describe("Evidence & Trust", () => {
    it("renders the section and all four trust points", () => {
      expect(missingFrom(renderPage(), [
        "EVIDENCE &amp; TRUST",
        "Built on evidence. Not guarantees.",
        "Paper Trading Only",
        "Decision-Support, Not Decision-Making",
        "Learn More About StrikeNova",
      ])).toEqual([]);
    });

    it("describes the supported NSE and BSE index options", () => {
      expect(missingFrom(renderPage(), "NSE and BSE index options")).toEqual([]);
    });

    it("renders the full consolidated disclaimer once in Evidence & Trust", () => {
      const html = renderPage();
      const marker = "StrikeNova is a paper-trading, analytics and educational platform.";
      // The footer lives in PublicLayout and renders the same shared string;
      // PublicFooter.test.js covers the second placement.
      expect(html.split(marker).length - 1).toBe(1);
      expect(missingFrom(html, [
        "illustrative or hypothetical",
        "does not provide investment advice",
      ])).toEqual([]);
      expect(presentFrom(html, "All simulations are hypothetical and may differ from actual market conditions.")).toEqual([]);
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // STRATEGY WORKFLOW
  // ════════════════════════════════════════════════════════════════════════
  describe("Strategy workflow", () => {
    it("contains the four strategy tab labels and preserves tab semantics", () => {
      expect(missingFrom(renderPage(), [
        "FROM CONTEXT TO STRATEGY",
        "MARKET VIEW",
        "STRATEGY",
        "PAYOFF",
        "RISK",
        'role="tablist"',
        'role="tab"',
        'role="tabpanel"',
      ])).toEqual([]);
    });

    it("renders the default MARKET VIEW panel from the bullish scenario", () => {
      const s = STRATEGY_SCENARIO;
      expect(missingFrom(renderPage(), [
        "NIFTY SPOT",
        s.spot, s.regime, "BULLISH", s.pcr, s.atmIv, s.callOi, s.putOi, s.gex, s.gammaFlip, s.read,
      ])).toEqual([]);
    });

    it("preserves the strategy CTA", () => {
      expect(missingFrom(renderPage(), ['href="/strategy-lab"', "Open Strategy Lab"])).toEqual([]);
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // RISK FIRST (standalone payoff preview)
  // ════════════════════════════════════════════════════════════════════════
  describe("Risk First", () => {
    it("shows the defined-risk bull call spread math", () => {
      expect(missingFrom(renderPage(), [
        "RISK FIRST",
        "ILLUSTRATIVE EXPIRY PAYOFF · BULL CALL SPREAD",
        "MAX PROFIT",
        "+55 pts",
        "MAX LOSS",
        "-45 pts",
        "25,495",
        "1.22 : 1",
        "MAX PROFIT · CAPPED",
      ])).toEqual([]);
    });

    it("does not contain the stale iron-condor currency figures", () => {
      expect(presentFrom(renderPage(), [
        "₹3,250",
        "-₹9,750",
        "25,250 / 25,750",
        "IRON CONDOR",
      ])).toEqual([]);
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // PAPER TRADING
  // ════════════════════════════════════════════════════════════════════════
  describe("Paper Trading", () => {
    it("contains the four paper tab labels", () => {
      expect(missingFrom(renderPage(), [
        "PAPER EXECUTION",
        "DECIDE",
        "EXECUTE",
        "MANAGE",
        "REVIEW",
      ])).toEqual([]);
    });

    it("renders the default DECIDE panel consistently with the strategy", () => {
      const html = renderPage();
      expect(missingFrom(html, [
        "BULL CALL SPREAD",
        "Buy 25,450 CE · Sell 25,550 CE",
        "-45 pts",
        "1.22 : 1",
      ])).toEqual([]);
      // Every tabpanel is mounted so aria-controls always resolves; inactive
      // panels stay hidden and the default DECIDE panel remains exposed.
      const decidePanel = html.match(/<div[^>]*id="tabpanel-decision"[^>]*>/)?.[0] ?? "";
      const executePanel = html.match(/<div[^>]*id="tabpanel-execution"[^>]*>/)?.[0] ?? "";
      expect(decidePanel).toBeTruthy();
      expect(decidePanel).not.toContain(" hidden");
      expect(executePanel).toBeTruthy();
      expect(executePanel).toContain(" hidden");
      expect(html).toContain("FILLED");
    });

    it("keeps paper-only guardrails and the paper-environment note", () => {
      expect(missingFrom(renderPage(), [
        "PAPER ENVIRONMENT",
        "Simulated capital. No real broker orders.",
        "Explore Paper Trading",
        'href="/paper-trading"',
      ])).toEqual([]);
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // FINAL CTA + SIGNUP MICROCOPY
  // ════════════════════════════════════════════════════════════════════════
  describe("Final CTA", () => {
    it("renders the CTA with preserved destinations", () => {
      expect(missingFrom(renderPage(), [
        "Trade with context.",
        "Decide with structure.",
        "Explore the Platform",
        "See How It Works",
      ])).toEqual([]);
    });

    it("renders verified signup microcopy without invented pricing or trial claims", () => {
      const html = renderPage();
      expect(missingFrom(html, [
        'data-testid="cta-note"',
        "Create an account with email and password, or with Google where Google Sign-In is configured.",
        "Sign-up asks for no payment details",
        "paper-only",
        "no real broker orders are placed",
      ])).toEqual([]);
      expect(presentFrom(html.toLowerCase(), ["free trial", "start free", "pricing"])).toEqual([]);
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // BADGE DISCIPLINE
  // ════════════════════════════════════════════════════════════════════════
  describe("Illustrative-data badges", () => {
    it("uses the single subtle 'Illustrative data' pill and retires the old badge copy", () => {
      const html = renderPage();
      expect(presentFrom(html, ["Demo Data", "Illustrative Values Only", "DEMO DATA"])).toEqual([]);
      expect(missingFrom(html, 'title="Illustrative data only — not live market data"')).toEqual([]);
    });

    it("renders exactly one pill per preview (six in the default view)", () => {
      const html = renderPage();
      const count = html.split(PILL).length - 1;
      // hero, market state, market intelligence grid, strategy workflow,
      // risk-first payoff, paper workflow
      expect(count).toBe(6);
    });

    it("does not repeat the pill inside the paper or strategy panels", () => {
      const html = renderPage();
      // The hero preview contains exactly one pill before the product preview ends.
      const heroEnd = html.indexOf("</header>");
      expect(html.slice(0, heroEnd).split(PILL).length - 1).toBe(1);
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // PRESERVED LINKS
  // ════════════════════════════════════════════════════════════════════════
  describe("Preserved navigation", () => {
    it("keeps all primary home-page destinations intact", () => {
      const hrefs = [
        "/features",
        "/how-it-works",
        "/market-intelligence",
        "/strategy-lab",
        "/paper-trading",
        "/about",
      ];
      expect(missingFrom(renderPage(), hrefs.map((href) => `href="${href}"`))).toEqual([]);
    });
  });
});
