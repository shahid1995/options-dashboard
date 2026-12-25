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
  // Single source of truth for the full landing-page disclaimer. The footer
  // imports this same string so the two placements never drift apart.
  disclaimer: `StrikeNova is a paper-trading, analytics and educational platform. All values, scenarios, payoffs, Greeks and execution simulations shown here or in the product are illustrative or hypothetical and may differ materially from actual market conditions, fills, costs, slippage and outcomes. StrikeNova does not provide investment advice, recommendations or assured returns, and nothing it presents is a recommendation to buy or sell any security. ${DATA_SOURCE_NOTE} You are solely responsible for your own trading decisions and for any real orders you place outside StrikeNova.`,
  ctaLabel: "Learn More About StrikeNova",
  ctaHref: "/about"
};
