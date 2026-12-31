"use client";
import { useIsMobile } from "@/lib/ui";
import { useAuthModal } from "@/components/public/AuthModalContext";
import { Section, Container } from "@/components/public/layout";
import { LinkButton } from "@/components/public/buttons";
import { DemoLabel, Eyebrow, SectionTitle } from "@/components/public/truth";
import { COLOR, TYPE, SPACE, RADIUS } from "@/components/public/tokens";
import { CTASection } from "@/components/public";
import { PaperDecision, PaperSimulation, PaperPosition, PaperReview } from "@/components/public/PaperWorkflowPanels";

import HomeHero from "@/components/public/HomeHero";
import SignalMetricOverview from "@/components/public/SignalMetricOverview";
import MarketIntelligenceGrid from "@/components/public/MarketIntelligenceGrid";
import EvidenceTrustSection from "@/components/public/EvidenceTrustSection";
import WorkflowTabs from "@/components/public/WorkflowTabs";
import PayoffChart from "@/components/public/PayoffChart";
import { derivePayoff } from "@/components/public/landingPayoff";

// Signup microcopy near the final CTA. Verified against AuthModal (email +
// password + display name, or Google where NEXT_PUBLIC_GOOGLE_CLIENT_ID is
// configured) and the absence of any billing or payment flow in the codebase:
// no free-trial or pricing claim is made here.
const SIGNUP_NOTE =
  "Create an account with email and password, or with Google where Google Sign-In is configured. Sign-up asks for no payment details, and all execution in StrikeNova is paper-only — no real broker orders are placed.";

function TransitionSection() {
  const steps = [
    { index: "01", title: "Read the market", body: "Bring option-chain data, open interest, implied volatility and Greeks into one market context." },
    { index: "02", title: "Understand structure", body: "Use positioning, GEX, gamma-flip context and volatility signals to understand what is shaping the market." },
    { index: "03", title: "Build the decision", body: "Move from context to strategy, payoff, risk and paper execution without leaving the workflow." },
  ];
  return (
    <Section>
      <Container maxWidth={1100}>
        <SectionTitle eyebrow="WHY STRIKENOVA" title="From market data to structured decisions." subtitle="The product is designed as a connected workflow, not a collection of unrelated charts." />
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(240px, 1fr))", gap: SPACE.comp }}>
          {steps.map((step) => (
            <div key={step.index} style={{ padding: SPACE.cardLg, background: COLOR.surface, border: `1px solid ${COLOR.border}`, borderRadius: RADIUS.lg }}>
              <div style={{ fontFamily: TYPE.fontData, color: COLOR.strategy, fontSize: TYPE.caption.size }}>{step.index}</div>
              <h3 style={{ margin: `${SPACE.small} 0`, color: COLOR.textPrimary, fontSize: TYPE.h4.size }}>{step.title}</h3>
              <p style={{ margin: 0, color: COLOR.textMuted, lineHeight: 1.7 }}>{step.body}</p>
            </div>
          ))}
        </div>
      </Container>
    </Section>
  );
}

function RiskFirstSection() {
  const isMobile = useIsMobile();
  const payoff = derivePayoff();
  const { strategy, longLeg, shortLeg } = payoff;
  const boundaries = [
    ["MAX LOSS", strategy.maxLoss, COLOR.negative],
    ["MAX PROFIT", strategy.maxProfit, COLOR.positive],
    ["BREAKEVEN", strategy.breakeven, COLOR.strategy],
    ["REWARD / RISK", strategy.rewardRisk, COLOR.strategy],
  ];
  return (
    <Section>
      <Container maxWidth={1100}>
        <SectionTitle eyebrow="RISK FIRST" title="Know the payoff before you know the outcome." subtitle="Explore payoff shape, maximum profit, maximum loss, breakeven and reward-to-risk before putting capital behind an idea." />
        <div style={{ borderTop: `1px solid ${COLOR.border}`, borderBottom: `1px solid ${COLOR.border}`, padding: `${SPACE.section} 0` }}>
          <div style={{ display: "grid", gridTemplateColumns: isMobile ? "1fr" : "minmax(0, 1.65fr) minmax(280px, 0.75fr)", gap: isMobile ? SPACE.section : SPACE.cardLg, alignItems: "start" }}>
            <div>
              <Eyebrow>{`ILLUSTRATIVE EXPIRY PAYOFF · ${strategy.name}`}</Eyebrow>
              <div style={{ marginTop: SPACE.comp, width: "100%", overflow: "hidden" }}>
                <PayoffChart fillOpacity={0.08} />
              </div>
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: SPACE.cardLg, paddingTop: isMobile ? 0 : SPACE.comp }}>
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: SPACE.comp }}>
                {boundaries.map(([label, value, color]) => (
                  <div key={label} style={{ paddingTop: SPACE.small, borderTop: `1px solid ${COLOR.borderSubtle}` }}>
                    <div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint }}>{label}</div>
                    <div style={{ marginTop: SPACE.xs, fontSize: TYPE.data.size, fontWeight: 700, color, fontFamily: TYPE.fontData }}>{value}</div>
                  </div>
                ))}
              </div>
              <div style={{ borderTop: `1px solid ${COLOR.borderSubtle}`, paddingTop: SPACE.comp }}>
                <div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint, marginBottom: SPACE.small }}>RISK BOUNDARIES</div>
                <div style={{ display: "grid", gap: SPACE.small }}>
                  <div style={{ display: "flex", justifyContent: "space-between", gap: SPACE.small, color: COLOR.textSecondary, fontSize: "0.75rem" }}><span>{payoff.belowStrikeLabel}</span><span style={{ fontFamily: TYPE.fontData, color: COLOR.negative }}>{strategy.maxLoss}</span></div>
                  <div style={{ display: "flex", justifyContent: "space-between", gap: SPACE.small, color: COLOR.textSecondary, fontSize: "0.75rem" }}><span>{payoff.rangeLabel}</span><span style={{ fontFamily: TYPE.fontData, color: COLOR.strategy }}>Payoff rises linearly</span></div>
                  <div style={{ display: "flex", justifyContent: "space-between", gap: SPACE.small, color: COLOR.textSecondary, fontSize: "0.75rem" }}><span>{payoff.aboveStrikeLabel}</span><span style={{ fontFamily: TYPE.fontData, color: COLOR.positive }}>{`${strategy.maxProfit} capped`}</span></div>
                </div>
              </div>
            </div>
          </div>
          <div style={{ marginTop: SPACE.cardLg, borderTop: `1px solid ${COLOR.borderSubtle}`, paddingTop: SPACE.cardLg }}>
            <div style={{ fontSize: TYPE.caption.size, color: COLOR.textFaint, marginBottom: SPACE.comp }}>WHAT THIS MEANS</div>
            <div style={{ display: "grid", gridTemplateColumns: isMobile ? "1fr" : "repeat(3, minmax(0, 1fr))", gap: SPACE.cardLg }}>
              <div><div style={{ fontFamily: TYPE.fontData, fontSize: TYPE.caption.size, color: COLOR.strategy }}>01 · LOSS CAPPED</div><p style={{ margin: `${SPACE.xs} 0 0`, color: COLOR.textMuted, fontSize: "0.75rem", lineHeight: 1.6 }}>{`The initial ${payoff.debitPoints}-point debit defines the maximum expiry loss.`}</p></div>
              <div><div style={{ fontFamily: TYPE.fontData, fontSize: TYPE.caption.size, color: COLOR.strategy }}>02 · BREAKEVEN VISIBLE</div><p style={{ margin: `${SPACE.xs} 0 0`, color: COLOR.textMuted, fontSize: "0.75rem", lineHeight: 1.6 }}>{`Profit begins above ${strategy.breakeven} before costs, slippage or early exit.`}</p></div>
              <div><div style={{ fontFamily: TYPE.fontData, fontSize: TYPE.caption.size, color: COLOR.strategy }}>03 · PROFIT CAPPED</div><p style={{ margin: `${SPACE.xs} 0 0`, color: COLOR.textMuted, fontSize: "0.75rem", lineHeight: 1.6 }}>{`The short ${shortLeg.strike} call caps the payoff at ${payoff.maxProfitAbs} points.`}</p></div>
            </div>
          </div>
          {/* One Illustrative data pill for this standalone payoff preview. */}
          <div style={{ marginTop: SPACE.comp }}><DemoLabel /></div>
        </div>
      </Container>
    </Section>
  );
}

export default function HomePage() {
  const { open: openAuth } = useAuthModal();

  // Strategy workflow panels are rendered by WorkflowTabs from the shared
  // STRATEGY_SCENARIO, so these steps only carry their navigation metadata.
  const strategySteps = [
    { id: "market", number: "01", label: "MARKET VIEW", sublabel: "Understand the environment" },
    { id: "strategy", number: "02", label: "STRATEGY", sublabel: "Choose the structure" },
    { id: "payoff", number: "03", label: "PAYOFF", sublabel: "See how it behaves" },
    { id: "risk", number: "04", label: "RISK", sublabel: "Know the boundaries" },
  ];

  const paperSteps = [
    { id: "decision", number: "01", label: "DECIDE", sublabel: "Evaluate the opportunity", content: <PaperDecision /> },
    { id: "execution", number: "02", label: "EXECUTE", sublabel: "Simulate the order", content: <PaperSimulation /> },
    { id: "management", number: "03", label: "MANAGE", sublabel: "Monitor the position", content: <PaperPosition /> },
    { id: "review", number: "04", label: "REVIEW", sublabel: "Turn outcome into evidence", content: <PaperReview /> },
  ];

  return (
    <>
      <HomeHero onGetStarted={() => openAuth("signup")} />
      <TransitionSection />
      <Section style={{ background: COLOR.baseElevated, borderTop: `1px solid ${COLOR.border}`, borderBottom: `1px solid ${COLOR.border}` }}>
        <Container maxWidth={1100}><SectionTitle eyebrow="MARKET STATE" title="Start with context, not isolated indicators." subtitle="See the market state, positioning and core option metrics together before moving into deeper analysis." /><SignalMetricOverview /></Container>
      </Section>
      <Section>
        <Container maxWidth={1100}><SectionTitle eyebrow="MARKET INTELLIGENCE" title="See what is shaping the market." subtitle="Positioning, volatility, Greeks and market structure become useful when read together." /><MarketIntelligenceGrid /><div style={{ textAlign: "center", marginTop: SPACE.section }}><LinkButton variant="primary" size="md" href="/market-intelligence" className="ds-focus-ring">Explore Market Intelligence <span aria-hidden="true">→</span></LinkButton></div></Container>
      </Section>
      <EvidenceTrustSection />
      <Section style={{ background: COLOR.baseElevated, borderTop: `1px solid ${COLOR.border}`, borderBottom: `1px solid ${COLOR.border}` }}>
        <Container maxWidth={1100}><SectionTitle eyebrow="FROM CONTEXT TO STRATEGY" title="Build the strategy. See the payoff. Understand the risk." subtitle="Move through the decision workflow without losing the market context that informed it." /><WorkflowTabs steps={strategySteps} defaultStep="market" ariaLabel="Strategy Lab" /><div style={{ textAlign: "center", marginTop: SPACE.cardLg }}><LinkButton variant="primary" size="md" href="/strategy-lab" className="ds-focus-ring">Open Strategy Lab <span aria-hidden="true">→</span></LinkButton></div></Container>
      </Section>
      <RiskFirstSection />
      <Section style={{ background: COLOR.baseElevated, borderTop: `1px solid ${COLOR.border}`, borderBottom: `1px solid ${COLOR.border}` }}>
        <Container maxWidth={1100}>
          <SectionTitle eyebrow="PAPER EXECUTION" title="Practice the workflow. Not your capital." subtitle="Decision, execution, position management, P&L and review in one environment." />
          <WorkflowTabs steps={paperSteps} defaultStep="decision" ariaLabel="Paper Trading" />
          <div style={{ display: "grid", gridTemplateColumns: "repeat(3, minmax(0, 1fr))", gap: SPACE.cardLg, marginTop: SPACE.cardLg, paddingTop: SPACE.cardLg, borderTop: `1px solid ${COLOR.borderSubtle}` }}>
            <div><div style={{ fontFamily: TYPE.fontData, fontSize: TYPE.caption.size, color: COLOR.strategy }}>01 · SIMULATE</div><p style={{ margin: `${SPACE.xs} 0 0`, color: COLOR.textMuted, fontSize: "0.75rem", lineHeight: 1.6 }}>Test an execution idea before real capital is exposed.</p></div>
            <div><div style={{ fontFamily: TYPE.fontData, fontSize: TYPE.caption.size, color: COLOR.strategy }}>02 · MANAGE</div><p style={{ margin: `${SPACE.xs} 0 0`, color: COLOR.textMuted, fontSize: "0.75rem", lineHeight: 1.6 }}>Follow the position, P&L and exposure as the idea evolves.</p></div>
            <div><div style={{ fontFamily: TYPE.fontData, fontSize: TYPE.caption.size, color: COLOR.strategy }}>03 · LEARN</div><p style={{ margin: `${SPACE.xs} 0 0`, color: COLOR.textMuted, fontSize: "0.75rem", lineHeight: 1.6 }}>Turn each simulated outcome into evidence for the next decision.</p></div>
          </div>
          <div style={{ marginTop: SPACE.cardLg, paddingTop: SPACE.comp, borderTop: `1px solid ${COLOR.borderSubtle}`, display: "flex", justifyContent: "space-between", alignItems: "center", gap: SPACE.comp, flexWrap: "wrap" }}>
            <div><div style={{ fontFamily: TYPE.fontData, fontSize: TYPE.caption.size, color: COLOR.textMuted }}>PAPER ENVIRONMENT</div><div style={{ marginTop: SPACE.xs, color: COLOR.textMuted, fontSize: "0.75rem" }}>Simulated capital. No real broker orders. Built to test decisions before capital is at risk.</div></div>
            <LinkButton variant="secondary" size="md" href="/paper-trading" className="ds-focus-ring">Explore Paper Trading <span aria-hidden="true">→</span></LinkButton>
          </div>
        </Container>
      </Section>
      <CTASection headline={<><span style={{ color: COLOR.strategy }}>Trade with context.</span> Decide with structure.</>} body="Explore the StrikeNova workflow from market state to strategy, risk and paper execution." primaryLabel="Explore the Platform" primaryHref="/features" secondaryLabel="See How It Works" secondaryHref="/how-it-works" note={SIGNUP_NOTE} />
    </>
  );
}
