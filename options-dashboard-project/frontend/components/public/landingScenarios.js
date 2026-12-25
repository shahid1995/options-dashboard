// =============================================================================
// StrikeNova Landing — Illustrative Scenario Definitions
// =============================================================================
// Three distinct, internally consistent mock snapshots for the public landing
// page. Every value is fictional and illustrative only — none of it is live
// market data or a market observation. Do not connect this module to any
// market-data provider or API.
//
// Shared fields: id, index, spot, regime, positioning, callOi, putOi, pcr,
// oiImbalance, oiBias, gex, atmIv, ivRegime, ivMarker, indiaVix, gammaFlip,
// callConcentration, putConcentration, direction, volatility, risk, read.
//
// Scenario-specific optional fields (consumers must guard them):
//   strength  — MARKET_STATE_SCENARIO only
//   greeks    — MARKET_STATE_SCENARIO and STRATEGY_SCENARIO
//   gammaScale — MARKET_STATE_SCENARIO only
//   structure, strategy, paper — STRATEGY_SCENARIO only
//
// Internal consistency conventions:
//   PCR            = put OI / call OI
//   OI imbalance   = (call OI - put OI) / (call OI + put OI), rounded to 0.1%
//   Positive GEX   = spot above the gamma flip (contained / mean-reverting)
//   Negative GEX   = spot below the gamma flip (move-amplifying)
// =============================================================================

export const HERO_SCENARIO = {
  id: "hero-balanced",
  index: "NIFTY",
  spot: "25,500",
  regime: "BALANCED",
  positioning: "CALL-HEAVY",
  callOi: "12.4M", // 12.4
  putOi: "11.1M", // 11.1
  pcr: "0.90", // 11.1 / 12.4 = 0.895
  oiImbalance: "+5.5%", // (12.4 - 11.1) / (12.4 + 11.1) = +5.53%
  oiBias: "Call-heavy",
  gex: "+18.4M",
  atmIv: "14.2%",
  ivRegime: "NORMAL",
  ivMarker: 45,
  indiaVix: "13.8",
  gammaFlip: "25,470",
  callConcentration: "25,600",
  putConcentration: "25,400",
  direction: "NEUTRAL",
  volatility: "MODERATE",
  risk: "CONTROLLED",
  read:
    "Balanced regime with call-heavy open interest and positive gamma. Spot trades above the gamma flip while implied volatility remains normal — an illustrative snapshot with controlled risk.",
};

export const MARKET_STATE_SCENARIO = {
  id: "market-state-bearish",
  index: "NIFTY",
  spot: "24,850",
  regime: "BEARISH",
  strength: 32, // 0 = bearish end of the spectrum, 100 = bullish end
  positioning: "CALL-HEAVY",
  callOi: "14.8M", // 14.8
  putOi: "10.9M", // 10.9
  pcr: "0.74", // 10.9 / 14.8 = 0.736
  oiImbalance: "+15.2%", // (14.8 - 10.9) / (14.8 + 10.9) = +15.18%
  oiBias: "Call-heavy",
  gex: "-9.6M", // negative gamma: spot (24,850) is below the flip (25,120)
  atmIv: "21.6%",
  ivRegime: "ELEVATED",
  ivMarker: 74,
  indiaVix: "22.4",
  gammaFlip: "25,120",
  callConcentration: "25,200",
  putConcentration: "24,700",
  // Price axis, ascending: spot sits below the gamma flip in negative gamma.
  gammaScale: [
    { label: "24,700", kind: "level" },
    { label: "24,850", kind: "spot" },
    { label: "25,120", kind: "flip" },
    { label: "25,300", kind: "level" },
  ],
  greeks: [
    { name: "Delta", value: "+0.43" },
    { name: "Gamma", value: "0.0014" },
    { name: "Theta", value: "-19.75" },
    { name: "Vega", value: "+12.80" },
  ],
  read:
    "Call-heavy positioning with elevated implied volatility. Spot trades below the gamma flip in negative gamma, an illustrative structure that can amplify moves in either direction.",
  direction: "BEARISH",
  volatility: "HIGH",
  risk: "ELEVATED",
};

export const STRATEGY_SCENARIO = {
  id: "strategy-bullish",
  index: "NIFTY",
  spot: "25,500",
  regime: "BULLISH",
  strength: 72,
  positioning: "PUT-HEAVY",
  callOi: "9.6M", // 9.6
  putOi: "13.8M", // 13.8
  pcr: "1.44", // 13.8 / 9.6 = 1.4375
  oiImbalance: "-17.9%", // (9.6 - 13.8) / (9.6 + 13.8) = -17.95%
  oiBias: "Put-heavy",
  gex: "+11.2M", // positive gamma: spot (25,500) is above the flip (25,380)
  atmIv: "16.4%",
  ivRegime: "MODERATE",
  ivMarker: 48,
  indiaVix: "15.6",
  gammaFlip: "25,380",
  callConcentration: "25,600",
  putConcentration: "25,400",
  greeks: [
    { name: "Delta", value: "+0.18" },
    { name: "Gamma", value: "0.0003" },
    { name: "Theta", value: "-7.15" },
    { name: "Vega", value: "+10.40" },
  ],
  structure: {
    support: "25,450",
    pivot: "25,500",
    resistance: "25,550",
  },
  strategy: {
    name: "BULL CALL SPREAD",
    description: "Defined-risk bullish structure using a debit spread.",
    legs: [
      { action: "BUY", strike: "25,450", type: "CE" },
      { action: "SELL", strike: "25,550", type: "CE" },
    ],
    debit: "45 pts",
    width: "100 pts",
    maxProfit: "+55 pts", // (25,550 - 25,450) - 45 = 55
    maxLoss: "-45 pts",
    breakeven: "25,495", // 25,450 + 45
    rewardRisk: "1.22 : 1", // 55 / 45 = 1.222
    fit: ["Bullish bias", "Put-heavy support", "1.22 : 1 R/R"],
    thesis:
      "Put-heavy positioning, positive gamma and spot above the gamma flip support a bullish bias. With moderate implied volatility, the example risks 45 points to target 55 points — a reward-to-risk ratio of 55 ÷ 45 = 1.22 : 1 before costs, slippage or early-exit effects.",
  },
  paper: {
    orderStatus: "FILLED",
    entry: "45.0", // matches strategy.debit ("45 pts")
    quantity: "1 Lot",
    environment: "PAPER",
    current: "58.5", // 45.0 + 13.5 unrealized
    unrealizedPnl: "+13.5 pts",
    outcome: "+13.5 pts",
    result: "POSITIVE",
  },
  read:
    "Put-heavy positioning with positive gamma and spot above the gamma flip. The bullish structure and moderate implied volatility favour a defined-risk debit spread such as the 25,450 / 25,550 bull call spread in this illustrative example.",
  direction: "BULLISH",
  volatility: "MODERATE",
  risk: "DEFINED",
};

export const LANDING_SCENARIOS = {
  hero: HERO_SCENARIO,
  marketState: MARKET_STATE_SCENARIO,
  strategy: STRATEGY_SCENARIO,
};
