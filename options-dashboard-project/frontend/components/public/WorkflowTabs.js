// =============================================================================
// WorkflowTabs — Decision Workflow: analytical progression interface
// 01 MARKET VIEW → 02 STRATEGY → 03 PAYOFF → 04 RISK
// =============================================================================
"use client";
import React, { useState } from "react";
import { COLOR, TYPE, SPACE, RADIUS, MOTION } from "@/components/public/tokens";
import { useIsMobile } from "@/lib/ui";
import { DemoLabel } from "@/components/public/truth";
import { STRATEGY_SCENARIO } from "./landingScenarios";

const DIRECTION_LABEL = { BULLISH: "Bullish", BEARISH: "Bearish", NEUTRAL: "Neutral" };
const STRATEGY_GREEKS = STRATEGY_SCENARIO.greeks;
const toNumber = (value) => Number(String(value).replace(/,/g, ""));
const formatIndian = (value) => Number(value).toLocaleString("en-IN");
const greekValue = (name) => STRATEGY_GREEKS.find((g) => g.name === name)?.value ?? "—";
const pointsValue = (value) => String(value).replace(" pts", "");
const signedWord = (value) =>
  pointsValue(value).replace("+", "positive ").replace("-", "negative ");

function Metric({ label, value, accent = false, note }) {
  return (
    <div>
      <div style={{ fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.06em", color: COLOR.textFaint, marginBottom: SPACE.xs }}>{label}</div>
      <div style={{ fontSize: "1.125rem", fontWeight: 700, color: accent ? COLOR.strategy : COLOR.textPrimary, fontFamily: TYPE.data }}>{value}</div>
      {note && <div style={{ marginTop: SPACE.xs, fontSize: "0.6875rem", color: COLOR.textMuted, lineHeight: 1.45 }}>{note}</div>}
    </div>
  );
}

const PANEL_LABEL_STYLE = { fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.06em", color: COLOR.textMuted, marginBottom: SPACE.xs };
const PANEL_HEADLINE_STYLE = { fontSize: "clamp(1.75rem, 4vw, 2.25rem)", fontWeight: 700, fontFamily: TYPE.data, lineHeight: 1 };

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
          <div style={{ fontSize: "1.5rem", fontWeight: 700, color: COLOR.textPrimary, fontFamily: TYPE.data, lineHeight: 1.1 }}>{strategy.name}</div>
          <div style={{ marginTop: SPACE.small, color: COLOR.textMuted, fontSize: "0.75rem", lineHeight: 1.5 }}>{strategy.description}</div>
        </div>
        <div>
          <div style={{ ...PANEL_LABEL_STYLE, marginBottom: SPACE.small }}>MARKET FIT</div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: SPACE.xs }}>
            {strategy.fit.map((item) => (
              <span key={item} style={{ display: "inline-flex", padding: `${SPACE.xs} ${SPACE.small}`, border: `1px solid ${COLOR.borderSubtle}`, color: item === accentChip ? COLOR.strategy : COLOR.textSecondary, fontFamily: TYPE.data, fontSize: "0.6875rem", borderRadius: RADIUS.sm }}>{item}</span>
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
                <span style={{ fontWeight: 700, color: leg.action === "BUY" ? COLOR.strategy : COLOR.textMuted, fontFamily: TYPE.data, fontSize: "0.75rem" }}>{leg.action}</span>
                <span style={{ color: COLOR.textPrimary, fontFamily: TYPE.data }}>{leg.strike}</span>
                <span style={{ color: COLOR.textMuted, fontFamily: TYPE.data }}>{leg.type}</span>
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
  const { strategy, spot } = STRATEGY_SCENARIO;
  const [longLeg, shortLeg] = strategy.legs;
  const axisMax = formatIndian(toNumber(shortLeg.strike) + parseInt(strategy.width, 10));
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: SPACE.cardLg }}>
      <div style={{ display: "grid", gridTemplateColumns: "minmax(0, 1.65fr) minmax(240px, 0.7fr)", gap: SPACE.cardLg, alignItems: "start" }}>
        <div>
          <div style={{ fontSize: "0.625rem", fontWeight: 600, letterSpacing: "0.08em", color: COLOR.textFaint, marginBottom: SPACE.small }}>{`ILLUSTRATIVE EXPIRY PAYOFF · ${strategy.name}`}</div>
          <div style={{ width: "100%", overflow: "hidden" }}>
            <svg viewBox="0 0 620 250" width="100%" height="250" role="img" aria-label={`Illustrative ${strategy.name.toLowerCase()} payoff. Maximum loss is ${signedWord(strategy.maxLoss)} points, breakeven is ${strategy.breakeven}, short strike is ${shortLeg.strike}, and maximum profit is ${signedWord(strategy.maxProfit)} points.`}>
              <line x1="48" y1="125" x2="590" y2="125" stroke={COLOR.border} strokeWidth="1.5" />
              <line x1="48" y1="70" x2="590" y2="70" stroke={COLOR.borderSubtle} strokeWidth="1" strokeDasharray="3 4" />
              <line x1="48" y1="170" x2="590" y2="170" stroke={COLOR.borderSubtle} strokeWidth="1" strokeDasharray="3 4" />

              <path d="M48 170 L160 170 L286 125" fill="none" stroke={COLOR.negative} strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" opacity="0.9" />
              <path d="M48 170 L160 170 L286 125 L48 125 Z" fill={COLOR.negative} opacity="0.09" />

              <path d="M286 125 L440 70 L590 70" fill="none" stroke={COLOR.positive} strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" />
              <path d="M286 125 L440 70 L590 70 L590 125 L286 125 Z" fill={COLOR.positive} opacity="0.09" />

              <line x1="286" y1="38" x2="286" y2="210" stroke={COLOR.strategy} strokeWidth="1" strokeDasharray="4 4" opacity="0.8" />
              <line x1="300" y1="38" x2="300" y2="210" stroke={COLOR.borderSubtle} strokeWidth="1" strokeDasharray="2 5" opacity="0.8" />
              <line x1="440" y1="38" x2="440" y2="210" stroke={COLOR.strategy} strokeWidth="1" strokeDasharray="4 4" opacity="0.65" />
              <circle cx="300" cy="120" r="4" fill={COLOR.textPrimary} />

              <text x="44" y="63" fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">{pointsValue(strategy.maxProfit)}</text>
              <text x="44" y="129" fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">0</text>
              <text x="44" y="174" fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">{pointsValue(strategy.maxLoss)}</text>

              <text x="160" y="216" fill={COLOR.textFaint} fontSize="10" textAnchor="middle" fontFamily="monospace">{longLeg.strike}</text>
              <text x="286" y="232" fill={COLOR.strategy} fontSize="9" textAnchor="middle" fontFamily="monospace">{`BREAKEVEN ${strategy.breakeven}`}</text>
              <text x="300" y="216" fill={COLOR.textPrimary} fontSize="10" textAnchor="middle" fontFamily="monospace">{`SPOT ${spot}`}</text>
              <text x="440" y="232" fill={COLOR.strategy} fontSize="9" textAnchor="middle" fontFamily="monospace">{`SHORT ${shortLeg.strike}`}</text>
              <text x="590" y="216" fill={COLOR.textFaint} fontSize="10" textAnchor="end" fontFamily="monospace">{axisMax}</text>

              <text x="82" y="158" fill={COLOR.negative} fontSize="9" fontWeight="700">MAX LOSS</text>
              <text x="475" y="63" fill={COLOR.positive} fontSize="9" fontWeight="700">MAX PROFIT · CAPPED</text>
            </svg>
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
  const { strategy } = STRATEGY_SCENARIO;
  const riskReward = strategy.rewardRisk.split(" : ").reverse().join(" : ");
  const profitPts = Math.abs(parseInt(strategy.maxProfit, 10));
  const lossPts = Math.abs(parseInt(strategy.maxLoss, 10));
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
  const [activeStep, setActiveStep] = useState(defaultStep || steps[0]?.id);
  const activeContent = steps.find((s) => s.id === activeStep)?.content;
  const strategyIds = ["market", "strategy", "payoff", "risk"];
  const isStrategyWorkflow = strategyIds.every((id) => steps.some((step) => step.id === id));
  const displayedContent = isStrategyWorkflow
    ? { market: <StrategyMarketPanel />, strategy: <StrategyStructurePanel />, payoff: <StrategyPayoffPanel />, risk: <StrategyRiskPanel /> }[activeStep]
    : activeContent;

  return (
    <div>
      <div role="tablist" aria-label={ariaLabel} style={{ display: "flex", gap: 0, marginBottom: SPACE.cardLg, flexDirection: isMobile ? "column" : "row" }}>
        {steps.map((step, index) => {
          const isActive = step.id === activeStep;
          const isLast = index === steps.length - 1;
          return (
            <React.Fragment key={step.id}>
              <button
                role="tab"
                aria-selected={isActive}
                aria-controls={`tabpanel-${step.id}`}
                id={`tab-${step.id}`}
                onClick={() => setActiveStep(step.id)}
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
                  minHeight: "auto",
                  gap: SPACE.xs,
                }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: SPACE.small, width: "100%" }}>
                  <span style={{ fontSize: "0.625rem", fontWeight: 700, fontFamily: TYPE.data, color: isActive ? COLOR.strategy : COLOR.textFaint, letterSpacing: "0.04em" }}>{step.number}</span>
                  <span style={{ fontSize: TYPE.caption.size, fontWeight: 700, letterSpacing: "0.06em", fontFamily: TYPE.data, textTransform: "uppercase", color: isActive ? COLOR.textPrimary : COLOR.textMuted }}>{step.label}</span>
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
      <div role="tabpanel" id={`tabpanel-${activeStep}`} aria-labelledby={`tab-${activeStep}`}>
        {displayedContent}
      </div>
      <div style={{ textAlign: "center", marginTop: SPACE.cardLg }}><DemoLabel style={{ fontSize: "0.625rem" }} /></div>
    </div>
  );
}
