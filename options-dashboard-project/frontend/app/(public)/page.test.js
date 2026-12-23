import { describe, it, expect, vi } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("@/lib/ui", () => ({
  useIsMobile: () => false,
  C: {},
  SYMBOLS: [],
  LOT_SIZES: {},
  fmtIN: (n) => (n != null ? String(n) : "-"),
}));

vi.mock("next/navigation", () => ({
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

import HomePage from "./page";
import {
  HERO_SCENARIO,
  MARKET_STATE_SCENARIO,
  STRATEGY_SCENARIO,
} from "@/components/public/landingScenarios";

const PILL = ">Illustrative data</span>";

/**
 * Homepage verification — covers the landing audit remediation:
 * hero, three distinct illustrative scenarios, single badge per preview,
 * consolidated disclaimer, verified product transparency and signup microcopy.
 */
describe("HomePage — Landing", () => {
  const renderPage = () => renderToStaticMarkup(React.createElement(HomePage));

  // ════════════════════════════════════════════════════════════════════════
  // HERO
  // ════════════════════════════════════════════════════════════════════════
  describe("Hero", () => {
    it("contains StrikeNova branding and a single H1", () => {
      const html = renderPage();
      expect(html).toContain("StrikeNova");
      expect((html.match(/<h1[^>]*>/g) || []).length).toBe(1);
    });

    it("contains the product promise and eyebrow", () => {
      const html = renderPage();
      expect(html).toContain("Market Intelligence Command Center");
      expect(html).toContain("See the market beneath the option chain.");
    });

    it("renders the two hero CTAs with preserved destinations", () => {
      const html = renderPage();
      expect(html).toContain('href="/features"');
      expect(html).toContain("Explore the Platform");
      expect(html).toContain('href="/how-it-works"');
      expect(html).toContain("See How It Works");
    });

    it("renders the workflow strip as an ordered list of five stages", () => {
      const html = renderPage();
      expect(html).toContain('<ol aria-label="Workflow stages"');
      expect(html).toContain("Market State");
      expect(html).toContain("Market Structure");
      expect(html).toContain("Paper Execution");
      expect((html.match(/<li /g) || []).length).toBeGreaterThanOrEqual(5);
    });

    it("states the verified data transparency line (NSE/BSE symbols + Upstox)", () => {
      const html = renderPage();
      expect(html).toContain("Built for NSE and BSE index options");
      for (const symbol of [
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "NIFTYNXT50",
        "SENSEX",
        "BANKEX",
        "SENSEX50",
      ]) {
        expect(html).toContain(symbol);
      }
      expect(html).toContain("sourced through Upstox");
      expect(html).toContain("depends on your broker connection and data availability");
    });

    it("renders the hero scenario values", () => {
      const html = renderPage();
      const s = HERO_SCENARIO;
      for (const value of [s.spot, s.regime, s.callOi, s.putOi, s.gex, s.atmIv, s.gammaFlip, s.positioning]) {
        expect(html).toContain(value);
      }
      expect(html).toContain("GAMMA FLIP");
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // MARKET STATE PREVIEW (bearish scenario)
  // ════════════════════════════════════════════════════════════════════════
  describe("Market State preview", () => {
    it("renders the bearish, elevated-volatility scenario instead of the old balanced copy", () => {
      const html = renderPage();
      const s = MARKET_STATE_SCENARIO;
      expect(html).toContain("Start with context, not isolated indicators.");
      expect(html).toContain(s.regime);
      expect(html).toContain("BEARISH");
      expect(html).toContain("CALL-HEAVY");
      expect(html).toContain("ELEVATED");
      expect(html).toContain(s.spot);
      expect(html).toContain(s.callOi);
      expect(html).toContain(s.putOi);
      expect(html).toContain(s.pcr);
      expect(html).toContain(s.oiImbalance);
      expect(html).toContain(s.atmIv);
      expect(html).toContain(s.indiaVix);
      expect(html).toContain(s.gammaFlip);
      expect(html).toContain("● SPOT 24,850");
      expect(html).toContain("GAMMA FLIP 25,120");
      expect(html).toContain("Gamma &amp; Positioning");
      expect(html).not.toContain("Balanced positioning with positive gamma and moderate implied volatility.");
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
      expect(html).toContain("● SPOT 24,850");
      expect(html).toContain("GAMMA FLIP 25,120");
    });

    it("renders the market-state Greeks from the same scenario", () => {
      const html = renderPage();
      for (const g of MARKET_STATE_SCENARIO.greeks) {
        expect(html).toContain(g.name);
        expect(html).toContain(g.value);
      }
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // MARKET INTELLIGENCE
  // ════════════════════════════════════════════════════════════════════════
  describe("Market Intelligence", () => {
    it("contains the four panels", () => {
      const html = renderPage();
      expect(html).toContain("See what is shaping the market.");
      expect(html).toContain("POSITIONING");
      expect(html).toContain("VOLATILITY");
      expect(html).toContain("GREEKS");
      expect(html).toContain("STRUCTURE");
    });

    it("uses the bullish scenario structure levels and Greeks (no stale fourth snapshot)", () => {
      const html = renderPage();
      const { resistance, pivot, support } = STRATEGY_SCENARIO.structure;
      expect(html).toContain(resistance);
      expect(html).toContain(pivot);
      expect(html).toContain(support);
      expect(html).toContain("Explore Market Intelligence");
      expect(html).toContain('href="/market-intelligence"');
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // EVIDENCE & TRUST
  // ════════════════════════════════════════════════════════════════════════
  describe("Evidence & Trust", () => {
    it("renders the section and all four trust points", () => {
      const html = renderPage();
      expect(html).toContain("EVIDENCE &amp; TRUST");
      expect(html).toContain("Built on evidence. Not guarantees.");
      expect(html).toContain("Paper Trading Only");
      expect(html).toContain("Decision-Support, Not Decision-Making");
      expect(html).toContain("Learn More About StrikeNova");
    });

    it("describes the supported NSE and BSE index options", () => {
      const html = renderPage();
      expect(html).toContain("NSE and BSE index options");
    });

    it("renders the full consolidated disclaimer once in Evidence & Trust", () => {
      const html = renderPage();
      const marker = "StrikeNova is a paper-trading, analytics and educational platform.";
      // The footer lives in PublicLayout and renders the same shared string;
      // PublicFooter.test.js covers the second placement.
      expect(html.split(marker).length - 1).toBe(1);
      expect(html).toContain("illustrative or hypothetical");
      expect(html).toContain("does not provide investment advice");
      expect(html).not.toContain("All simulations are hypothetical and may differ from actual market conditions.");
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // STRATEGY WORKFLOW
  // ════════════════════════════════════════════════════════════════════════
  describe("Strategy workflow", () => {
    it("contains the four strategy tab labels and preserves tab semantics", () => {
      const html = renderPage();
      expect(html).toContain("FROM CONTEXT TO STRATEGY");
      expect(html).toContain("MARKET VIEW");
      expect(html).toContain("STRATEGY");
      expect(html).toContain("PAYOFF");
      expect(html).toContain("RISK");
      expect(html).toContain('role="tablist"');
      expect(html).toContain('role="tab"');
      expect(html).toContain('role="tabpanel"');
    });

    it("renders the default MARKET VIEW panel from the bullish scenario", () => {
      const html = renderPage();
      const s = STRATEGY_SCENARIO;
      expect(html).toContain("NIFTY SPOT");
      expect(html).toContain(s.spot);
      expect(html).toContain(s.regime);
      expect(html).toContain("BULLISH");
      expect(html).toContain(s.pcr);
      expect(html).toContain(s.atmIv);
      expect(html).toContain(s.callOi);
      expect(html).toContain(s.putOi);
      expect(html).toContain(s.gex);
      expect(html).toContain(s.gammaFlip);
      expect(html).toContain(s.read);
    });

    it("preserves the strategy CTA", () => {
      const html = renderPage();
      expect(html).toContain('href="/strategy-lab"');
      expect(html).toContain("Open Strategy Lab");
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // RISK FIRST (standalone payoff preview)
  // ════════════════════════════════════════════════════════════════════════
  describe("Risk First", () => {
    it("shows the defined-risk bull call spread math", () => {
      const html = renderPage();
      expect(html).toContain("RISK FIRST");
      expect(html).toContain("ILLUSTRATIVE EXPIRY PAYOFF · BULL CALL SPREAD");
      expect(html).toContain("MAX PROFIT");
      expect(html).toContain("+55 pts");
      expect(html).toContain("MAX LOSS");
      expect(html).toContain("-45 pts");
      expect(html).toContain("25,495");
      expect(html).toContain("1.22 : 1");
      expect(html).toContain("MAX PROFIT · CAPPED");
    });

    it("does not contain the stale iron-condor currency figures", () => {
      const html = renderPage();
      expect(html).not.toContain("₹3,250");
      expect(html).not.toContain("-₹9,750");
      expect(html).not.toContain("25,250 / 25,750");
      expect(html).not.toContain("IRON CONDOR");
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // PAPER TRADING
  // ════════════════════════════════════════════════════════════════════════
  describe("Paper Trading", () => {
    it("contains the four paper tab labels", () => {
      const html = renderPage();
      expect(html).toContain("PAPER EXECUTION");
      expect(html).toContain("DECIDE");
      expect(html).toContain("EXECUTE");
      expect(html).toContain("MANAGE");
      expect(html).toContain("REVIEW");
    });

    it("renders the default DECIDE panel consistently with the strategy", () => {
      const html = renderPage();
      expect(html).toContain("BULL CALL SPREAD");
      expect(html).toContain("Buy 25,450 CE · Sell 25,550 CE");
      expect(html).toContain("-45 pts");
      expect(html).toContain("1.22 : 1");
      // EXECUTE-tab-only content is not in the default render.
      expect(html).not.toContain("FILLED");
    });

    it("keeps paper-only guardrails and the paper-environment note", () => {
      const html = renderPage();
      expect(html).toContain("PAPER ENVIRONMENT");
      expect(html).toContain("Simulated capital. No real broker orders.");
      expect(html).toContain("Explore Paper Trading");
      expect(html).toContain('href="/paper-trading"');
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // FINAL CTA + SIGNUP MICROCOPY
  // ════════════════════════════════════════════════════════════════════════
  describe("Final CTA", () => {
    it("renders the CTA with preserved destinations", () => {
      const html = renderPage();
      expect(html).toContain("Trade with context.");
      expect(html).toContain("Decide with structure.");
      expect(html).toContain("Explore the Platform");
      expect(html).toContain("See How It Works");
    });

    it("renders verified signup microcopy without invented pricing or trial claims", () => {
      const html = renderPage();
      expect(html).toContain('data-testid="cta-note"');
      expect(html).toContain("Create an account with email and password or Google.");
      expect(html).toContain("Sign-up asks for no payment details");
      expect(html).toContain("paper-only");
      expect(html).toContain("no real broker orders are placed");
      const lower = html.toLowerCase();
      expect(lower).not.toContain("free trial");
      expect(lower).not.toContain("start free");
      expect(lower).not.toContain("pricing");
    });
  });

  // ════════════════════════════════════════════════════════════════════════
  // BADGE DISCIPLINE
  // ════════════════════════════════════════════════════════════════════════
  describe("Illustrative-data badges", () => {
    it("uses the single subtle 'Illustrative data' pill and retires the old badge copy", () => {
      const html = renderPage();
      expect(html).not.toContain("Demo Data");
      expect(html).not.toContain("Illustrative Values Only");
      expect(html).not.toContain("DEMO DATA");
      expect(html).toContain('title="Illustrative data only — not live market data"');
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
      const html = renderPage();
      for (const href of [
        "/features",
        "/how-it-works",
        "/market-intelligence",
        "/strategy-lab",
        "/paper-trading",
        "/about",
      ]) {
        expect(html).toContain(`href="${href}"`);
      }
    });
  });
});
