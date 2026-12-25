// =============================================================================
// PayoffChart — Shared illustrative expiry payoff SVG
// =============================================================================
// Used by both the homepage Risk First preview and the Strategy workflow PAYOFF
// tab. All values come from derivePayoff(STRATEGY_SCENARIO).
// =============================================================================

import React from "react";
import { COLOR } from "./tokens";
import { STRATEGY_SCENARIO } from "./landingScenarios";
import { derivePayoff } from "./landingPayoff";

export default function PayoffChart({
  scenario = STRATEGY_SCENARIO,
  fillOpacity = 0.09,
}) {
  const payoff = derivePayoff(scenario);
  const { strategy, spot, longLeg, shortLeg, axisMax } = payoff;

  return (
    <svg
      viewBox="0 0 620 250"
      width="100%"
      height="250"
      role="img"
      aria-label={payoff.ariaLabel}
    >
      <line x1="48" y1="125" x2="590" y2="125" stroke={COLOR.border} strokeWidth="1.5" />
      <line x1="48" y1="70" x2="590" y2="70" stroke={COLOR.borderSubtle} strokeWidth="1" strokeDasharray="3 4" />
      <line x1="48" y1="170" x2="590" y2="170" stroke={COLOR.borderSubtle} strokeWidth="1" strokeDasharray="3 4" />

      <path d="M48 170 L160 170 L286 125" fill="none" stroke={COLOR.negative} strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" opacity="0.9" />
      <path d="M48 170 L160 170 L286 125 L48 125 Z" fill={COLOR.negative} opacity={fillOpacity} />

      <path d="M286 125 L440 70 L590 70" fill="none" stroke={COLOR.positive} strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" />
      <path d="M286 125 L440 70 L590 70 L590 125 L286 125 Z" fill={COLOR.positive} opacity={fillOpacity} />

      <line x1="286" y1="38" x2="286" y2="210" stroke={COLOR.strategy} strokeWidth="1" strokeDasharray="4 4" opacity="0.8" />
      <line x1="300" y1="38" x2="300" y2="210" stroke={COLOR.borderSubtle} strokeWidth="1" strokeDasharray="2 5" opacity="0.8" />
      <line x1="440" y1="38" x2="440" y2="210" stroke={COLOR.strategy} strokeWidth="1" strokeDasharray="4 4" opacity="0.65" />
      <circle cx="300" cy="120" r="4" fill={COLOR.textPrimary} />

      <text x="44" y="63" fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">{payoff.maxProfitPoints}</text>
      <text x="44" y="129" fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">0</text>
      <text x="44" y="174" fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">{payoff.maxLossPoints}</text>

      <text x="160" y="216" fill={COLOR.textFaint} fontSize="10" textAnchor="middle" fontFamily="monospace">{longLeg.strike}</text>
      <text x="286" y="232" fill={COLOR.strategy} fontSize="9" textAnchor="middle" fontFamily="monospace">{`BREAKEVEN ${strategy.breakeven}`}</text>
      <text x="300" y="216" fill={COLOR.textPrimary} fontSize="10" textAnchor="middle" fontFamily="monospace">{`SPOT ${spot}`}</text>
      <text x="440" y="232" fill={COLOR.strategy} fontSize="9" textAnchor="middle" fontFamily="monospace">{`SHORT ${shortLeg.strike}`}</text>
      <text x="590" y="216" fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">{axisMax}</text>

      <text x="82" y="158" fill={COLOR.negative} fontSize="9" fontWeight="700">MAX LOSS</text>
      <text x="475" y="63" fill={COLOR.positive} fontSize="9" fontWeight="700">MAX PROFIT · CAPPED</text>
    </svg>
  );
}
