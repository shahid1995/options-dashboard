// =============================================================================
// StrikeNova Public Home — Evidence & Trust Section Content Contract
// =============================================================================
// Static content separated from presentation logic.
// Per specs/001-evidence-trust-section/contracts/content.md
// =============================================================================

import { SUPPORTED_INDICES_COPY, DATA_SOURCE_NOTE } from "./landingCopy";

export const evidenceTrustContent = {
  eyebrow: "EVIDENCE & TRUST",
  title: "Built on evidence. Not guarantees.",
  description: `StrikeNova turns market data into structured analytical workflows for ${SUPPORTED_INDICES_COPY}. All outputs are designed to support your decision-making process, not to predict the future.`,
  points: [
    {
      title: "Decision-Support, Not Decision-Making",
      body: "StrikeNova provides analytical layers and quant tools to help you evaluate market conditions. The final trading decision is always yours."
    },
    {
      title: "Paper Trading Only",
      body: "All execution simulation within StrikeNova is paper-only. No real capital is at risk when you use this platform."
    },
    {
      title: "Transparency Over Hype",
      body: "StrikeNova exposes its analytical methods, assumptions, and limitations. We prefer you understand the tool deeply over trusting it blindly."
    },
    {
      title: "Uncertainty Is Inherent",
      body: "Options markets are inherently uncertain. No analytical framework eliminates risk. Past analytical outputs do not guarantee future outcomes."
    }
  ],
  glossaryTitle: "Key options concepts, in plain language",
  glossaryIntro:
    "The previews on this page use a small set of options metrics. Here is what each one measures and what it does not.",
  glossary: [
    {
      term: "GEX",
      expansion: "Gamma Exposure",
      body: "An estimate of option-market gamma exposure across strikes. Positive GEX is associated with contained, mean-reverting behaviour in this illustrative convention, while negative GEX is associated with move-amplifying behaviour. It is a model estimate, not a trade signal.",
    },
    {
      term: "Gamma Flip",
      expansion: "Gamma-sign transition level",
      body: "The spot level where estimated net gamma exposure changes sign. Illustrative previews mark whether spot sits above or below that level to give context on how hedging flows may behave. It is not a price forecast.",
    },
    {
      term: "PCR",
      expansion: "Put-Call Ratio",
      body: "Put open interest divided by call open interest. Above 1 means more put open interest than call open interest; below 1 means the reverse. PCR describes positioning, not a standalone direction call.",
    },
    {
      term: "Greeks",
      expansion: "Delta, Gamma, Theta, Vega",
      body: "Sensitivity measures for an option position: Delta for underlying price, Gamma for how Delta changes, Theta for time decay, and Vega for implied-volatility sensitivity. Values on this page are illustrative only.",
    },
    {
      term: "Implied Volatility (IV)",
      expansion: "Options-implied volatility",
      body: "The options market's implied expectation of future price movement, expressed as an annualised percentage. Higher IV means richer option premiums. The previews contrast ATM IV with India VIX for context and are illustrative only.",
    },
  ],
  faqTitle: "Common questions",
  faqs: [
    {
      question: "What is StrikeNova?",
      answer:
        "StrikeNova is an options analytics and educational paper-trading platform for NSE and BSE index options. It brings market state, positioning, Greeks, strategy structure and risk into one workflow; execution inside StrikeNova is simulated only.",
    },
    {
      question: "Is the data on this page live?",
      answer:
        "No. Every value, scenario, payoff, Greek and execution preview on the public landing page is fictional and illustrative. Signed-in product views use data only when a connection and data source are available.",
    },
    {
      question: "Does StrikeNova place real broker orders?",
      answer:
        "No. All execution in StrikeNova is paper-only. Simulated orders and P&L are for practice and education, and no real broker orders are placed from the platform.",
    },
    {
      question: "Does StrikeNova forecast prices or guarantee returns?",
      answer:
        "No. StrikeNova provides decision-support context, not investment advice or assured outcomes. Options involve risk and no analytical framework removes uncertainty.",
    },
  ],
  // Single source of truth for the full landing-page disclaimer. The footer
  // imports this same string so the two placements never drift apart.
  disclaimer: `StrikeNova is a paper-trading, analytics and educational platform. All values, scenarios, payoffs, Greeks and execution simulations shown here or in the product are illustrative or hypothetical and may differ materially from actual market conditions, fills, costs, slippage and outcomes. StrikeNova does not provide investment advice, recommendations or assured returns, and nothing it presents is a recommendation to buy or sell any security. ${DATA_SOURCE_NOTE} You are solely responsible for your own trading decisions and for any real orders you place outside StrikeNova.`,
  ctaLabel: "Learn More About StrikeNova",
  ctaHref: "/about"
};
