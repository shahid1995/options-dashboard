// =============================================================================
// StrikeNova Landing — Shared illustrative expiry payoff SVG
// =============================================================================
// Used by both the homepage Risk First preview and the Strategy workflow PAYOFF
// tab. All labels and SVG geometry are derived from derivePayoff(scenario).
// =============================================================================

import React from "react";
import { COLOR } from "./tokens";
import { STRATEGY_SCENARIO } from "./landingScenarios";
import { derivePayoff, formatIndian, toNumber } from "./landingPayoff";

const PLOT_LEFT = 48;
const PLOT_RIGHT = 590;
const ZERO_Y = 125;
const PROFIT_Y = 70;
const LOSS_Y = 170;
const AXIS_TOP = 38;
const AXIS_BOTTOM = 210;
const AXIS_FLOOR_Y = 216;
const AXIS_LABEL_Y = 232;

const round = (value) => Math.round(value * 10) / 10;

// Pure presentation geometry so the SVG shape and the scenario numbers cannot
// drift apart. Exported for focused geometry tests.
export function derivePayoffGeometry(payoff) {
  const { strategy, spot, longLeg, shortLeg } = payoff;

  const longStrike = toNumber(longLeg.strike);
  const shortStrike = toNumber(shortLeg.strike);
  const breakevenPrice = toNumber(strategy.breakeven);
  const spotPrice = toNumber(spot);
  const axisMaxPrice = toNumber(payoff.axisMax);
  const maxProfit = Math.max(payoff.maxProfitAbs, 0);
  const maxLoss = Math.max(payoff.maxLossAbs, 0);
  const isBull = longStrike <= shortStrike;

  const prices = [longStrike, shortStrike, breakevenPrice, spotPrice, axisMaxPrice].filter(
    (value) => Number.isFinite(value)
  );
  const dataMin = Math.min(...prices);
  const dataMax = Math.max(...prices);
  const priceSpan = Math.max(dataMax - dataMin, 1);
  const chartMin = dataMin - priceSpan * 0.25;
  const chartMax = dataMax;
  const chartSpan = chartMax - chartMin;

  const xOf = (price) =>
    round(PLOT_LEFT + ((price - chartMin) / chartSpan) * (PLOT_RIGHT - PLOT_LEFT));
  const yOfPayoff = (value) => {
    if (value >= 0) {
      if (maxProfit <= 0) return ZERO_Y;
      return round(ZERO_Y - (Math.min(value, maxProfit) / maxProfit) * (ZERO_Y - PROFIT_Y));
    }
    if (maxLoss <= 0) return ZERO_Y;
    return round(ZERO_Y + (Math.min(-value, maxLoss) / maxLoss) * (LOSS_Y - ZERO_Y));
  };
  const payoffAt = (price) => {
    if (longStrike === shortStrike) return isBull ? maxProfit : -maxLoss;
    if (isBull) {
      if (price <= longStrike) return -maxLoss;
      if (price >= shortStrike) return maxProfit;
      const t = (price - longStrike) / (shortStrike - longStrike);
      return -maxLoss + t * (maxProfit + maxLoss);
    }
    if (price <= shortStrike) return maxProfit;
    if (price >= longStrike) return -maxLoss;
    const t = (price - shortStrike) / (longStrike - shortStrike);
    return maxProfit - t * (maxProfit + maxLoss);
  };

  const longX = xOf(longStrike);
  const shortX = xOf(shortStrike);
  const spotX = xOf(spotPrice);
  const breakevenX = xOf(breakevenPrice);
  const spotY = yOfPayoff(payoffAt(spotPrice));
  const totalPayoff = maxProfit + maxLoss;
  const zeroPrice = totalPayoff > 0
    ? isBull
      ? longStrike + (maxLoss / totalPayoff) * (shortStrike - longStrike)
      : shortStrike + (maxProfit / totalPayoff) * (longStrike - shortStrike)
    : longStrike;
  const zeroX = xOf(zeroPrice);

  // Bull spreads lose on the left and profit on the right; bear spreads are
  // the mirror image.
  const profitStroke = isBull
    ? `M${zeroX} ${ZERO_Y} L${shortX} ${PROFIT_Y} L${PLOT_RIGHT} ${PROFIT_Y}`
    : `M${PLOT_LEFT} ${PROFIT_Y} L${shortX} ${PROFIT_Y} L${zeroX} ${ZERO_Y}`;
  const profitFill = isBull
    ? `M${zeroX} ${ZERO_Y} L${shortX} ${PROFIT_Y} L${PLOT_RIGHT} ${PROFIT_Y} L${PLOT_RIGHT} ${ZERO_Y} Z`
    : `M${PLOT_LEFT} ${PROFIT_Y} L${shortX} ${PROFIT_Y} L${zeroX} ${ZERO_Y} L${PLOT_LEFT} ${ZERO_Y} Z`;
  const lossStroke = isBull
    ? `M${PLOT_LEFT} ${LOSS_Y} L${longX} ${LOSS_Y} L${zeroX} ${ZERO_Y}`
    : `M${zeroX} ${ZERO_Y} L${longX} ${LOSS_Y} L${PLOT_RIGHT} ${LOSS_Y}`;
  const lossFill = isBull
    ? `M${PLOT_LEFT} ${LOSS_Y} L${longX} ${LOSS_Y} L${zeroX} ${ZERO_Y} L${PLOT_LEFT} ${ZERO_Y} Z`
    : `M${zeroX} ${ZERO_Y} L${longX} ${LOSS_Y} L${PLOT_RIGHT} ${LOSS_Y} L${PLOT_RIGHT} ${ZERO_Y} Z`;

  const lossLabelX = round(
    isBull ? (PLOT_LEFT + longX) / 2 : (longX + PLOT_RIGHT) / 2
  );
  const profitLabelX = round(
    isBull ? (shortX + PLOT_RIGHT) / 2 : (PLOT_LEFT + shortX) / 2
  );
  const rightAxisLabel = formatIndian(Math.round(chartMax));

  return {
    isBull,
    longX,
    shortX,
    spotX,
    breakevenX,
    spotY,
    zeroX,
    profitStroke,
    profitFill,
    lossStroke,
    lossFill,
    lossLabelX,
    profitLabelX,
    rightAxisLabel,
  };
}

export default function PayoffChart({
  scenario = STRATEGY_SCENARIO,
  fillOpacity = 0.09,
}) {
  const payoff = derivePayoff(scenario);
  const { strategy, spot, longLeg, shortLeg } = payoff;
  const {
    longX,
    shortX,
    spotX,
    breakevenX,
    spotY,
    profitStroke,
    profitFill,
    lossStroke,
    lossFill,
    lossLabelX,
    profitLabelX,
    rightAxisLabel,
  } = derivePayoffGeometry(payoff);

  return (
    <svg
      viewBox="0 0 620 250"
      width="100%"
      height="250"
      role="img"
      aria-label={payoff.ariaLabel}
    >
      <line x1={PLOT_LEFT} y1={ZERO_Y} x2={PLOT_RIGHT} y2={ZERO_Y} stroke={COLOR.border} strokeWidth="1.5" />
      <line x1={PLOT_LEFT} y1={PROFIT_Y} x2={PLOT_RIGHT} y2={PROFIT_Y} stroke={COLOR.borderSubtle} strokeWidth="1" strokeDasharray="3 4" />
      <line x1={PLOT_LEFT} y1={LOSS_Y} x2={PLOT_RIGHT} y2={LOSS_Y} stroke={COLOR.borderSubtle} strokeWidth="1" strokeDasharray="3 4" />

      <path d={lossStroke} fill="none" stroke={COLOR.negative} strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" opacity="0.9" />
      <path d={lossFill} fill={COLOR.negative} opacity={fillOpacity} />

      <path d={profitStroke} fill="none" stroke={COLOR.positive} strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" />
      <path d={profitFill} fill={COLOR.positive} opacity={fillOpacity} />

      <line x1={breakevenX} y1={AXIS_TOP} x2={breakevenX} y2={AXIS_BOTTOM} stroke={COLOR.strategy} strokeWidth="1" strokeDasharray="4 4" opacity="0.8" />
      <line x1={spotX} y1={AXIS_TOP} x2={spotX} y2={AXIS_BOTTOM} stroke={COLOR.borderSubtle} strokeWidth="1" strokeDasharray="2 5" opacity="0.8" />
      <line x1={shortX} y1={AXIS_TOP} x2={shortX} y2={AXIS_BOTTOM} stroke={COLOR.strategy} strokeWidth="1" strokeDasharray="4 4" opacity="0.65" />
      <circle cx={spotX} cy={spotY} r="4" fill={COLOR.textPrimary} />

      <text x="44" y={round(PROFIT_Y - 7)} fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">{payoff.maxProfitPoints}</text>
      <text x="44" y={ZERO_Y + 4} fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">0</text>
      <text x="44" y={round(LOSS_Y + 4)} fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">{payoff.maxLossPoints}</text>

      <text x={longX} y={AXIS_FLOOR_Y} fill={COLOR.textFaint} fontSize="10" textAnchor="middle" fontFamily="monospace">{longLeg.strike}</text>
      <text x={breakevenX} y={AXIS_LABEL_Y} fill={COLOR.strategy} fontSize="9" textAnchor="middle" fontFamily="monospace">{`BREAKEVEN ${strategy.breakeven}`}</text>
      <text x={spotX} y={AXIS_FLOOR_Y} fill={COLOR.textPrimary} fontSize="10" textAnchor="middle" fontFamily="monospace">{`SPOT ${spot}`}</text>
      <text x={shortX} y={AXIS_LABEL_Y} fill={COLOR.strategy} fontSize="9" textAnchor="middle" fontFamily="monospace">{`SHORT ${shortLeg.strike}`}</text>
      <text x={PLOT_RIGHT} y={AXIS_FLOOR_Y} fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">{rightAxisLabel}</text>

      <text x={lossLabelX} y={round(LOSS_Y - 12)} fill={COLOR.negative} fontSize="9" fontWeight="700" textAnchor="middle">MAX LOSS</text>
      <text x={profitLabelX} y={round(PROFIT_Y - 7)} fill={COLOR.positive} fontSize="9" fontWeight="700" textAnchor="middle">MAX PROFIT · CAPPED</text>
    </svg>
  );
}
