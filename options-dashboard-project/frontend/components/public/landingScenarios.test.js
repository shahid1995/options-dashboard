import { describe, it, expect } from "vitest";
import {
  HERO_SCENARIO,
  MARKET_STATE_SCENARIO,
  STRATEGY_SCENARIO,
  LANDING_SCENARIOS,
} from "./landingScenarios";

const num = (s) => Number(String(s).replace(/[,%+]/g, "").replace("M", ""));
const pct = (s) => Number(String(s).replace(/[%+]/g, ""));

describe("Landing scenarios — three distinct, internally consistent snapshots", () => {
  const scenarios = [HERO_SCENARIO, MARKET_STATE_SCENARIO, STRATEGY_SCENARIO];

  it("exports exactly three scenarios", () => {
    expect(Object.keys(LANDING_SCENARIOS)).toEqual(["hero", "marketState", "strategy"]);
    expect(new Set(scenarios.map((s) => s.id)).size).toBe(3);
  });

  it("uses three different regimes, VIX values and OI snapshots, and the market-state spot is distinct", () => {
    // Hero and Strategy both sit at 25,500 on purpose (the hero snapshot is
    // the shared reference), but Market State is a clearly different level.
    expect(new Set(scenarios.map((s) => s.spot)).size).toBe(2);
    expect(MARKET_STATE_SCENARIO.spot).not.toBe(HERO_SCENARIO.spot);
    expect(MARKET_STATE_SCENARIO.spot).not.toBe(STRATEGY_SCENARIO.spot);
    expect(new Set(scenarios.map((s) => s.regime)).size).toBe(3);
    expect(new Set(scenarios.map((s) => s.indiaVix)).size).toBe(3);
    expect(new Set(scenarios.map((s) => `${s.callOi}/${s.putOi}`)).size).toBe(3);
    expect(new Set(scenarios.map((s) => s.pcr)).size).toBe(3);
    expect(new Set(scenarios.map((s) => s.gammaFlip)).size).toBe(3);
  });

  it("each scenario has its own read text", () => {
    expect(scenarios.every((s) => typeof s.read === "string" && s.read.length > 0)).toBe(true);
    expect(new Set(scenarios.map((s) => s.read)).size).toBe(3);
  });

  it("positioning labels match the OI bias labels", () => {
    scenarios.forEach((s) => {
      expect(s.positioning).toBe(s.oiBias.toUpperCase());
    });
  });

  it("exports scenarios only as named exports", async () => {
    const module = await import("./landingScenarios");
    expect(module.default).toBeUndefined();
    expect(module.LANDING_SCENARIOS).toBeDefined();
  });

  describe.each([
    ["hero", HERO_SCENARIO],
    ["market state", MARKET_STATE_SCENARIO],
    ["strategy", STRATEGY_SCENARIO],
  ])("%s scenario math", (_name, s) => {
    it("PCR equals put OI ÷ call OI (rounded to 2dp)", () => {
      const expected = num(s.putOi) / num(s.callOi);
      expect(num(s.pcr)).toBeCloseTo(expected, 2);
    });

    it("OI imbalance equals (call − put) ÷ (call + put)", () => {
      const call = num(s.callOi);
      const put = num(s.putOi);
      const expected = ((call - put) / (call + put)) * 100;
      expect(pct(s.oiImbalance)).toBeCloseTo(expected, 1);
    });

    it("OI bias label matches the sign of the imbalance", () => {
      const positive = pct(s.oiImbalance) > 0;
      expect(s.oiBias).toBe(positive ? "Call-heavy" : "Put-heavy");
    });

    it("GEX sign matches whether spot is above (positive) or below (negative) the gamma flip", () => {
      const gex = num(s.gex);
      const above = num(s.spot) > num(s.gammaFlip);
      expect(gex > 0).toBe(above);
      expect(s.gex.startsWith(above ? "+" : "-")).toBe(true);
    });

    it("gamma scale is ascending and places spot and flip on the right side of zero", () => {
      if (!s.gammaScale) return;
      const values = s.gammaScale.map((m) => num(m.label));
      expect(values).toEqual([...values].sort((a, b) => a - b));
      const spot = s.gammaScale.find((m) => m.kind === "spot");
      const flip = s.gammaScale.find((m) => m.kind === "flip");
      expect(spot.label).toBe(s.spot);
      expect(flip.label).toBe(s.gammaFlip);
      expect(num(spot.label) < num(flip.label)).toBe(num(s.gex) < 0);
    });
  });

  it("market state scenario is bearish, call-heavy, high volatility and negative gamma", () => {
    const s = MARKET_STATE_SCENARIO;
    expect(s.regime).toBe("BEARISH");
    expect(s.direction).toBe("BEARISH");
    expect(s.positioning).toBe("CALL-HEAVY");
    expect(s.volatility).toBe("HIGH");
    expect(s.risk).toBe("ELEVATED");
    expect(s.ivRegime).toBe("ELEVATED");
    expect(pct(s.oiImbalance)).toBeGreaterThan(0);
    expect(num(s.gex)).toBeLessThan(0);
    expect(s.ivMarker).toBeGreaterThan(50);
  });

  it("strategy scenario is bullish, put-heavy, positive gamma and supports the bull call spread", () => {
    const s = STRATEGY_SCENARIO;
    expect(s.regime).toBe("BULLISH");
    expect(s.direction).toBe("BULLISH");
    expect(s.positioning).toBe("PUT-HEAVY");
    expect(pct(s.oiImbalance)).toBeLessThan(0);
    expect(num(s.gex)).toBeGreaterThan(0);
    expect(s.ivMarker).toBeLessThan(50);
  });

  describe("strategy bull call spread math", () => {
    const { strategy, structure, spot, gammaFlip } = STRATEGY_SCENARIO;
    const [longLeg, shortLeg] = strategy.legs;
    const longStrike = num(longLeg.strike);
    const shortStrike = num(shortLeg.strike);
    const debit = parseInt(strategy.debit, 10);
    const width = parseInt(strategy.width, 10);

    it("is a long lower-strike call / short higher-strike call spread", () => {
      expect(strategy.name).toBe("BULL CALL SPREAD");
      expect(longLeg).toMatchObject({ action: "BUY", type: "CE" });
      expect(shortLeg).toMatchObject({ action: "SELL", type: "CE" });
      expect(shortStrike).toBeGreaterThan(longStrike);
    });

    it("width equals the strike distance", () => {
      expect(shortStrike - longStrike).toBe(width);
    });

    it("max loss equals the debit and max profit equals width − debit", () => {
      expect(debit).toBe(45);
      expect(parseInt(strategy.maxLoss, 10)).toBe(-debit);
      expect(parseInt(strategy.maxProfit, 10)).toBe(width - debit);
      expect(width - debit).toBe(55);
    });

    it("breakeven equals long strike + debit", () => {
      expect(num(strategy.breakeven)).toBe(longStrike + debit);
      expect(strategy.breakeven).toBe("25,495");
    });

    it("reward-to-risk equals max profit ÷ max loss", () => {
      const rr = parseInt(strategy.maxProfit, 10) / debit;
      expect(strategy.rewardRisk).toBe(`${rr.toFixed(2)} : 1`);
      expect(strategy.rewardRisk).toBe("1.22 : 1");
    });

    it("strikes bracket the pivot and spot sits between the flip and the short strike", () => {
      expect(longStrike).toBe(num(structure.support));
      expect(num(structure.pivot)).toBe(num(spot));
      expect(shortStrike).toBe(num(structure.resistance));
      expect(num(gammaFlip)).toBeLessThan(num(spot));
      expect(num(spot)).toBeLessThan(shortStrike);
    });

    it("market fit chips agree with the scenario", () => {
      expect(strategy.fit).toContain("Bullish bias");
      expect(strategy.fit).toContain(`${strategy.rewardRisk} R/R`);
      expect(strategy.thesis).toContain("55 ÷ 45 = 1.22 : 1");
    });

    it("paper execution fields stay consistent with the strategy and P&L", () => {
      const { paper } = STRATEGY_SCENARIO;
      expect(Number(paper.entry)).toBe(debit);
      expect(Number(paper.current) - Number(paper.entry)).toBeCloseTo(13.5, 1);
      expect(paper.unrealizedPnl).toBe("+13.5 pts");
      expect(paper.outcome).toBe(paper.unrealizedPnl);
      expect(paper.result).toBe("POSITIVE");
    });
  });
});
