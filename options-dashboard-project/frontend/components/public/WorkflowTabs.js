// =============================================================================
// WorkflowTabs — Decision Workflow: analytical progression interface
// 01 MARKET VIEW → 02 STRATEGY → 03 PAYOFF → 04 RISK
// =============================================================================
"use client";
import React, { useState, useRef } from "react";
import { COLOR, TYPE, SPACE, RADIUS, MOTION } from "@/components/public/tokens";
import { useIsMobile } from "@/lib/ui";
import { DemoLabel } from "@/components/public/truth";
import { STRATEGY_SCENARIO } from "./landingScenarios";
import { derivePayoff, toNumber } from "./landingPayoff";
import PayoffChart from "./PayoffChart";

const DIRECTION_LABEL = { BULLISH: "Bullish", BEARISH: "Bearish", NEUTRAL: "Neutral" };
const STRATEGY_GREEKS = STRATEGY_SCENARIO.greeks;
const greekValue = (name) => STRATEGY_GREEKS.find((g) => g.name === name)?.value ?? "—";

function Metric({ label, value, accent = false, note }) {
  return (
    <div>
      <div style={{ fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.06em", color: COLOR.textFaint, marginBottom: SPACE.xs }}>{label}</div>
      <div style={{ fontSize: "1.125rem", fontWeight: 700, color: accent ? COLOR.strategy : COLOR.textPrimary, fontFamily: TYPE.fontData }}>{value}</div>
      {note && <div style={{ marginTop: SPACE.xs, fontSize: "0.6875rem", color: COLOR.textMuted, lineHeight: 1.45 }}>{note}</div>}
    </div>
  );
}

const PANEL_LABEL_STYLE = { fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.06em", color: COLOR.textMuted, marginBottom: SPACE.xs };
const PANEL_HEADLINE_STYLE = { fontSize: "clamp(1.75rem, 4vw, 2.25rem)", fontWeight: 700, fontFamily: TYPE.fontData, lineHeight: 1 };

function StrategyMarketPanel() {
  const s = STRATEGY_SCENARIO;
  const aboveFlip = toNumber(s.spot) > toNumber(s.gammaFlip);
  const directionLabel = DIRECTION_LABEL[s.direction] || s.direction;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: SPACE.cardLg }}>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(2, minmax(0, 1fr))", gap: SPACE.cardLg }}>
        <div>
          <div style={PANEL_LABEL_STYLE}>{s.index} SPOT</div>
          <div style={{ ...PANEL_HEADLINE_STYLE, color: COLOR.textPrimary }}>{s.spot}</div>
          <div style={{ marginTop: SPACE.small, color: COLOR.textMuted, fontSize: "0.75rem" }}>{`${s.oiBias} positioning · spot ${aboveFlip ? "above" : "below"} gamma flip`}</div>
        </div>
        <div>
          <div style={PANEL_LABEL_STYLE}>MARKET STATE</div>
          <div style={{ ...PANEL_HEADLINE_STYLE, color: s.direction === "BEARISH" ? COLOR.negative : COLOR.positive }}>{s.regime}</div>
          <div style={{ marginTop: SPACE.small, color: COLOR.textMuted, fontSize: "0.75rem" }}>{`${directionLabel} bias with ${String(s.volatility).toLowerCase()} volatility`}</div>
        </div>
      </div>
      <div style={{ height: 1, background: COLOR.borderSubtle }} />
      <div className="wf-metric-grid" style={{ display: "grid", gridTemplateColumns: "repeat(4, minmax(0, 1fr))", gap: SPACE.comp }}>
        <Metric label="PCR" value={s.pcr} />
        <Metric label="ATM IV" value={s.atmIv} />
        <Metric label="CALL OI" value={s.callOi} />
        <Metric label="PUT OI" value={s.putOi} />
        <Metric label="GEX" value={s.gex} accent />
        <Metric label="GAMMA FLIP" value={s.gammaFlip} />
        <Metric label="INDIA VIX" value={s.indiaVix} />
        <Metric label="VOL REGIME" value={s.ivRegime} />
      </div>
      <div style={{ paddingTop: SPACE.comp }}>
        <div style={{ fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.08em", color: COLOR.textMuted, marginBottom: SPACE.small }}>MARKET READ</div>
        <p style={{ margin: 0, color: COLOR.textSecondary, fontSize: "0.8125rem", lineHeight: 1.7 }}>
          {s.read}
        </p>
      </div>
    </div>
  );
}

function StrategyStructurePanel() {
  const { strategy } = STRATEGY_SCENARIO;
  const legs = strategy.legs;
  const accentChip = `${strategy.rewardRisk} R/R`;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: SPACE.cardLg }}>
      <div style={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1fr)", gap: SPACE.cardLg }}>
        <div>
          <div style={PANEL_LABEL_STYLE}>STRUCTURE</div>
          <div style={{ fontSize: "1.5rem", fontWeight: 700, color: COLOR.textPrimary, fontFamily: TYPE.fontData, lineHeight: 1.1 }}>{strategy.name}</div>
          <div style={{ marginTop: SPACE.small, color: COLOR.textMuted, fontSize: "0.75rem", lineHeight: 1.5 }}>{strategy.description}</div>
        </div>
        <div>
          <div style={{ ...PANEL_LABEL_STYLE, marginBottom: SPACE.small }}>MARKET FIT</div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: SPACE.xs }}>
            {strategy.fit.map((item) => (
              <span key={item} style={{ display: "inline-flex", padding: `${SPACE.xs} ${SPACE.small}`, border: `1px solid ${COLOR.borderSubtle}`, color: item === accentChip ? COLOR.strategy : COLOR.textSecondary, fontFamily: TYPE.fontData, fontSize: "0.6875rem", borderRadius: RADIUS.sm }}>{item}</span>
            ))}
          </div>
        </div>
      </div>
      <div style={{ height: 1, background: COLOR.borderSubtle }} />
      <div style={{ display: "grid", gridTemplateColumns: "minmax(0, 1.2fr) minmax(0, 0.8fr)", gap: SPACE.cardLg }}>
        <div>
          <div style={{ ...PANEL_LABEL_STYLE, marginBottom: SPACE.small }}>OPTION LEGS</div>
          <div style={{ display: "flex", flexDirection: "column", gap: SPACE.xs }}>
            {legs.map((leg) => (
              <div key={`${leg.action}-${leg.strike}-${leg.type}`} style={{ display: "grid", gridTemplateColumns: "60px 1fr 40px", alignItems: "center", gap: SPACE.small, padding: `${SPACE.small} ${SPACE.comp}`, borderTop: `1px solid ${COLOR.borderSubtle}` }}>
                <span style={{ fontWeight: 700, color: leg.action === "BUY" ? COLOR.strategy : COLOR.textMuted, fontFamily: TYPE.fontData, fontSize: "0.75rem" }}>{leg.action}</span>
                <span style={{ color: COLOR.textPrimary, fontFamily: TYPE.fontData }}>{leg.strike}</span>
                <span style={{ color: COLOR.textMuted, fontFamily: TYPE.fontData }}>{leg.type}</span>
              </div>
            ))}
          </div>
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: SPACE.comp }}>
          <Metric label="DEBIT" value={strategy.debit} />
          <Metric label="SPREAD WIDTH" value={strategy.width} />
          <Metric label="MAX PROFIT" value={strategy.maxProfit} accent />
          <Metric label="MAX LOSS" value={strategy.maxLoss} />
        </div>
      </div>
      <div style={{ paddingTop: SPACE.small }}>
        <div style={{ fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.08em", color: COLOR.textMuted, marginBottom: SPACE.small }}>WHY THIS STRUCTURE?</div>
        <p style={{ margin: 0, color: COLOR.textSecondary, fontSize: "0.8125rem", lineHeight: 1.7 }}>
          {strategy.thesis}
        </p>
      </div>
    </div>
  );
}

function StrategyPayoffPanel() {
  const payoff = derivePayoff(STRATEGY_SCENARIO);
  const { strategy, longLeg, shortLeg } = payoff;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: SPACE.cardLg }}>
      <div style={{ display: "grid", gridTemplateColumns: "minmax(0, 1.65fr) minmax(240px, 0.7fr)", gap: SPACE.cardLg, alignItems: "start" }}>
        <div>
          <div style={{ fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.08em", color: COLOR.textFaint, marginBottom: SPACE.small }}>{`ILLUSTRATIVE EXPIRY PAYOFF · ${strategy.name}`}</div>
          <div style={{ width: "100%", overflow: "hidden" }}>
            <PayoffChart scenario={STRATEGY_SCENARIO} fillOpacity={0.09} />
          </div>
        </div>
        <div style={{ display: "flex", flexDirection: "column", gap: SPACE.comp }}>
          <Metric label="MAX PROFIT" value={strategy.maxProfit} accent />
          <Metric label="MAX LOSS" value={strategy.maxLoss} />
          <Metric label="BREAKEVEN" value={strategy.breakeven} />
          <Metric label="REWARD / RISK" value={strategy.rewardRisk} accent />
        </div>
      </div>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(3, minmax(0, 1fr))", gap: SPACE.comp, borderTop: `1px solid ${COLOR.borderSubtle}`, paddingTop: SPACE.comp }}>
        <Metric label={`BELOW ${longLeg.strike}`} value={strategy.maxLoss} note="Maximum defined loss at expiry" />
        <Metric label={`${strategy.breakeven} BREAKEVEN`} value="0 pts" note="Profit begins above this level" />
        <Metric label={`ABOVE ${shortLeg.strike}`} value={strategy.maxProfit} note="Maximum profit at expiry" accent />
      </div>
    </div>
  );
}

function StrategyRiskPanel() {
  const { strategy, riskRewardInverse: riskReward, maxProfitAbs: profitPts, maxLossAbs: lossPts } = derivePayoff(STRATEGY_SCENARIO);
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: SPACE.cardLg }}>
      <div style={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1fr)", gap: SPACE.cardLg }}>
        <div>
          <div style={{ fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.08em", color: COLOR.textFaint, marginBottom: SPACE.small }}>DECISION BOUNDARIES</div>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: SPACE.cardLg }}>
            <Metric label="MAX LOSS" value={strategy.maxLoss} />
            <Metric label="MAX PROFIT" value={strategy.maxProfit} accent />
            <Metric label="BREAKEVEN" value={strategy.breakeven} />
            <Metric label="RISK / REWARD" value={riskReward} accent />
          </div>
        </div>
        <div>
          <div style={{ fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.08em", color: COLOR.textFaint, marginBottom: SPACE.small }}>POSITION GREEKS</div>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: SPACE.cardLg }}>
            <Metric label="DELTA" value={greekValue("Delta")} />
            <Metric label="GAMMA" value={greekValue("Gamma")} />
            <Metric label="THETA" value={greekValue("Theta")} />
            <Metric label="VEGA" value={greekValue("Vega")} />
          </div>
        </div>
      </div>
      <div style={{ height: 1, background: COLOR.borderSubtle }} />
      <div>
        <div style={{ fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.08em", color: COLOR.textFaint, marginBottom: SPACE.small }}>RISK NOTES</div>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(3, minmax(0, 1fr))", gap: SPACE.comp }}>
          {[
            ["LOSS IS CAPPED", "The long call limits downside to the initial debit at expiry."],
            ["PROFIT IS CAPPED", "The short call limits upside once the spread reaches full width."],
            ["R/R IS EXPLICIT", `${profitPts} points of upside are targeted against ${lossPts} points of defined risk.`],
          ].map(([title, body]) => (
            <div key={title} style={{ paddingTop: SPACE.comp, borderTop: `1px solid ${COLOR.borderSubtle}` }}>
              <div style={{ fontSize: "0.625rem", fontWeight: 700, letterSpacing: "0.06em", color: COLOR.textSecondary, marginBottom: SPACE.xs }}>{title}</div>
              <div style={{ fontSize: "0.75rem", lineHeight: 1.6, color: COLOR.textMuted }}>{body}</div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

export default function WorkflowTabs({ steps, defaultStep, ariaLabel }) {
  const isMobile = useIsMobile();
  const orientation = isMobile ? "vertical" : "horizontal";
  const [activeStep, setActiveStep] = useState(defaultStep || steps[0]?.id);
  const tabRefs = useRef([]);
  const strategyIds = ["market", "strategy", "payoff", "risk"];
  const isStrategyWorkflow = strategyIds.every((id) => steps.some((step) => step.id === id));
  const strategyPanels = {
    market: <StrategyMarketPanel />,
    strategy: <StrategyStructurePanel />,
    payoff: <StrategyPayoffPanel />,
    risk: <StrategyRiskPanel />,
  };
  const panelContentFor = (step) => (isStrategyWorkflow ? strategyPanels[step.id] : step.content);

  const selectAndFocus = (index) => {
    const next = steps[index];
    if (!next) return;
    setActiveStep(next.id);
    tabRefs.current[index]?.focus();
  };

  const handleTabKeyDown = (event, index) => {
    const forwardKey = orientation === "vertical" ? "ArrowDown" : "ArrowRight";
    const backwardKey = orientation === "vertical" ? "ArrowUp" : "ArrowLeft";
    let nextIndex = null;
    if (event.key === forwardKey) nextIndex = (index + 1) % steps.length;
    else if (event.key === backwardKey) nextIndex = (index - 1 + steps.length) % steps.length;
    else if (event.key === "Home") nextIndex = 0;
    else if (event.key === "End") nextIndex = steps.length - 1;
    if (nextIndex === null) return;
    event.preventDefault();
    selectAndFocus(nextIndex);
  };

  return (
    <div>
      <div
        role="tablist"
        aria-label={ariaLabel}
        aria-orientation={orientation}
        style={{ display: "flex", gap: 0, marginBottom: SPACE.cardLg, flexDirection: isMobile ? "column" : "row" }}
      >
        {steps.map((step, index) => {
          const isActive = step.id === activeStep;
          const isLast = index === steps.length - 1;
          return (
            <React.Fragment key={step.id}>
              <button
                ref={(el) => { tabRefs.current[index] = el; }}
                role="tab"
                aria-selected={isActive}
                aria-controls={`tabpanel-${step.id}`}
                id={`tab-${step.id}`}
                tabIndex={isActive ? 0 : -1}
                onClick={() => setActiveStep(step.id)}
                onKeyDown={(event) => handleTabKeyDown(event, index)}
                className="ds-focus-ring"
                style={{
                  flex: 1,
                  display: "flex",
                  flexDirection: "column",
                  alignItems: isMobile ? "flex-start" : "center",
                  textAlign: "left",
                  padding: `${SPACE.comp} ${SPACE.compLg}`,
                  background: "transparent",
                  border: "none",
                  borderBottom: isMobile ? "none" : `2px solid ${isActive ? COLOR.strategy : "transparent"}`,
                  borderLeft: isMobile ? `2px solid ${isActive ? COLOR.strategy : COLOR.border}` : "none",
                  cursor: "pointer",
                  transition: `border-color ${MOTION.fast}, background ${MOTION.fast}`,
                  borderRadius: 0,
                  minHeight: isMobile ? 44 : "auto",
                  gap: SPACE.xs,
                }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: SPACE.small, width: "100%" }}>
                  <span style={{ fontSize: "0.625rem", fontWeight: 700, fontFamily: TYPE.fontData, color: isActive ? COLOR.strategy : COLOR.textFaint, letterSpacing: "0.04em" }}>{step.number}</span>
                  <span style={{ fontSize: TYPE.caption.size, fontWeight: 700, letterSpacing: "0.06em", fontFamily: TYPE.fontData, textTransform: "uppercase", color: isActive ? COLOR.textPrimary : COLOR.textMuted }}>{step.label}</span>
                </div>
                <span style={{ fontSize: "0.6875rem", color: isActive ? COLOR.textSecondary : COLOR.textFaint, lineHeight: 1.4 }}>{step.sublabel}</span>
              </button>
              {!isLast && !isMobile && (
                <div style={{ display: "flex", alignItems: "center", paddingBottom: "2rem", flexShrink: 0 }} aria-hidden="true">
                  <div style={{ width: "2rem", height: 1, background: COLOR.borderSubtle }} />
                  <svg width="6" height="8" viewBox="0 0 6 8" fill="none" style={{ marginLeft: -1 }} aria-hidden="true"><path d="M0 0 L6 4 L0 8 Z" fill={COLOR.borderSubtle} /></svg>
                </div>
              )}
            </React.Fragment>
          );
        })}
      </div>
      {steps.map((step) => {
        const isActive = step.id === activeStep;
        return (
          <div
            key={step.id}
            role="tabpanel"
            id={`tabpanel-${step.id}`}
            aria-labelledby={`tab-${step.id}`}
            hidden={!isActive}
            tabIndex={isActive ? 0 : -1}
          >
            {panelContentFor(step)}
          </div>
        );
      })}
      <div style={{ textAlign: "center", marginTop: SPACE.cardLg }}><DemoLabel style={{ fontSize: "0.625rem" }} /></div>
    </div>
  );
}
