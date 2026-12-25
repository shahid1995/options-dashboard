// =============================================================================
// StrikeNova Landing — Shared payoff derivations
// =============================================================================
// Single source of truth for the payoff numbers, labels and SVG copy used by
// the homepage Risk First section and the Strategy workflow PAYOFF/RISK tabs.
// Everything derives from STRATEGY_SCENARIO so the previews cannot drift apart.
// =============================================================================

import { STRATEGY_SCENARIO } from "./landingScenarios";

export const toNumber = (value) => Number(String(value).replace(/,/g, ""));
export const formatIndian = (value) => Number(value).toLocaleString("en-IN");
export const pointsValue = (value) => String(value).replace(" pts", "");
export const signedWord = (value) =>
  pointsValue(value).replace("+", "positive ").replace("-", "negative ");

export function derivePayoff(scenario = STRATEGY_SCENARIO) {
  const { strategy, spot } = scenario;
  const [longLeg, shortLeg] = strategy.legs;
  const axisMax = formatIndian(
    toNumber(shortLeg.strike) + Number.parseInt(strategy.width, 10)
  );
  const maxProfitPoints = pointsValue(strategy.maxProfit);
  const maxLossPoints = pointsValue(strategy.maxLoss);
  const maxProfitAbs = Math.abs(Number.parseInt(strategy.maxProfit, 10));
  const maxLossAbs = Math.abs(Number.parseInt(strategy.maxLoss, 10));
  const debitPoints = Math.abs(Number.parseInt(strategy.debit, 10));
  const riskRewardInverse = strategy.rewardRisk.split(" : ").reverse().join(" : ");

  return {
    scenario,
    strategy,
    spot,
    longLeg,
    shortLeg,
    axisMax,
    maxProfitPoints,
    maxLossPoints,
    maxProfitAbs,
    maxLossAbs,
    debitPoints,
    riskRewardInverse,
    belowStrikeLabel: `Below ${longLeg.strike}`,
    rangeLabel: `${longLeg.strike} → ${shortLeg.strike}`,
    aboveStrikeLabel: `Above ${shortLeg.strike}`,
    ariaLabel:
      `Illustrative ${strategy.name.toLowerCase()} payoff. Maximum loss is ` +
      `${signedWord(strategy.maxLoss)} points, breakeven is ${strategy.breakeven}, ` +
      `short strike is ${shortLeg.strike}, and maximum profit is ` +
      `${signedWord(strategy.maxProfit)} points.`,
  };
}
