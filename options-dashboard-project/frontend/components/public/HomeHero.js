// =============================================================================
// HomeHero — Homepage V2 hero: clear product promise + visible analytical system
// =============================================================================
"use client";
import React from "react";
import { COLOR, TYPE, SPACE, RADIUS } from "@/components/public/tokens";
import { useIsMobile } from "@/lib/ui";
import PrimaryCTA from "./PrimaryCTA";
import SecondaryCTA from "./SecondaryCTA";
import { DemoLabel } from "./truth";
import { HERO_SCENARIO } from "./landingScenarios";
import { DATA_TRANSPARENCY } from "./landingCopy";

const WORKFLOW_STAGES = ["Market State", "Market Structure", "Strategy", "Risk", "Paper Execution"];

function HeroSignal({ label, value, detail, emphasis }) {
  return (
    <div
      style={{
        minWidth: 0,
        padding: SPACE.comp,
        border: `1px solid ${COLOR.border}`,
        background: COLOR.surface,
        borderRadius: RADIUS.md,
      }}
    >
      <div style={{ fontSize: TYPE.caption.size, color: COLOR.textMuted, letterSpacing: "0.08em" }}>
        {label}
      </div>
      <div
        style={{
          marginTop: SPACE.xs,
          fontFamily: TYPE.fontData,
          fontSize: TYPE.data.size,
          fontWeight: 700,
          color: emphasis || COLOR.textPrimary,
        }}
      >
        {value}
      </div>
      <div style={{ marginTop: SPACE.xs, fontSize: TYPE.caption.size, color: COLOR.textMuted }}>
        {detail}
      </div>
    </div>
  );
}

export default function HomeHero({ onGetStarted }) {
  const isMobile = useIsMobile();
  const s = HERO_SCENARIO;

  return (
    <header
      style={{
        position: "relative",
        overflow: "hidden",
        background: COLOR.base,
        borderBottom: `1px solid ${COLOR.border}`,
      }}
    >
      <div
        aria-hidden="true"
        style={{
          position: "absolute",
          inset: 0,
          backgroundImage: `linear-gradient(${COLOR.borderSubtle} 1px, transparent 1px), linear-gradient(90deg, ${COLOR.borderSubtle} 1px, transparent 1px)`,
          backgroundSize: "48px 48px",
          maskImage: "linear-gradient(to bottom, black 0%, transparent 78%)",
          WebkitMaskImage: "linear-gradient(to bottom, black 0%, transparent 78%)",
          opacity: 0.42,
          pointerEvents: "none",
        }}
      />

      <div
        style={{
          position: "relative",
          maxWidth: 1200,
          margin: "0 auto",
          padding: isMobile ? `${SPACE.sectionLg} ${SPACE.compLg}` : `${SPACE.heroCompact} ${SPACE.compLg} ${SPACE.group}`,
          display: "grid",
          gridTemplateColumns: isMobile ? "1fr" : "minmax(0, 1.05fr) minmax(360px, 0.95fr)",
          gap: isMobile ? SPACE.sectionLg : SPACE.group,
          alignItems: "center",
        }}
      >
        <div className="sn-fade">
          <div
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: SPACE.small,
              marginBottom: isMobile ? SPACE.compLg : SPACE.comp,
              color: COLOR.textSecondary,
              fontSize: TYPE.labelSmall.size,
              fontWeight: 700,
              letterSpacing: "0.12em",
              textTransform: "uppercase",
            }}
          >
            <span
              aria-hidden="true"
              style={{ width: 7, height: 7, borderRadius: "50%", background: COLOR.strategy }}
            />
            Market Intelligence Command Center
          </div>

          <h1
            style={{
              margin: 0,
              fontSize: TYPE.displayH1.size,
              lineHeight: 1.04,
              fontWeight: TYPE.displayH1.weight,
              letterSpacing: TYPE.displayH1.letterSpacing,
              color: COLOR.textPrimary,
              maxWidth: "13ch",
            }}
          >
            See the market beneath the option chain.
          </h1>

          <p
            style={{
              margin: `${SPACE.comp} 0 0`,
              color: COLOR.textMuted,
              fontSize: TYPE.bodyLarge.size,
              lineHeight: 1.65,
              maxWidth: "54ch",
            }}
          >
            StrikeNova brings positioning, volatility, Greeks, risk and strategy analysis into one structured decision workflow with paper-only execution and clearly labelled illustrative previews.
          </p>

          <div
            style={{
              display: "flex",
              flexDirection: isMobile ? "column" : "row",
              alignItems: isMobile ? "stretch" : "center",
              flexWrap: "wrap",
              gap: SPACE.comp,
              marginTop: SPACE.cardLg,
            }}
          >
            <PrimaryCTA onClick={onGetStarted}>
              Create Account
            </PrimaryCTA>
            <SecondaryCTA href="/features">
              Explore the Platform
            </SecondaryCTA>
            <SecondaryCTA href="/how-it-works">
              See How It Works
            </SecondaryCTA>
          </div>

          <ol
            aria-label="Workflow stages"
            style={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              columnGap: SPACE.small,
              rowGap: SPACE.xs,
              margin: `${SPACE.card} 0 0`,
              padding: 0,
              listStyle: "none",
            }}
          >
            {WORKFLOW_STAGES.map((stage, index) => (
              <li
                key={stage}
                style={{ display: "inline-flex", alignItems: "center", gap: SPACE.small }}
              >
                <span
                  style={{
                    color: COLOR.textSecondary,
                    fontSize: TYPE.bodySmall.size,
                    fontWeight: 500,
                    whiteSpace: "nowrap",
                  }}
                >
                  {stage}
                </span>
                {index < WORKFLOW_STAGES.length - 1 && (
                  <span
                    aria-hidden="true"
                    style={{ color: COLOR.strategy, fontSize: "0.8125rem", lineHeight: 1 }}
                  >
                    →
                  </span>
                )}
              </li>
            ))}
          </ol>

          <p
            style={{
              margin: `${SPACE.comp} 0 0`,
              color: COLOR.textMuted,
              fontSize: TYPE.caption.size,
              lineHeight: 1.6,
              maxWidth: "58ch",
            }}
          >
            {DATA_TRANSPARENCY}
          </p>
        </div>

        <div
          aria-label="Illustrative StrikeNova market intelligence preview"
          style={{
            padding: SPACE.comp,
            background: COLOR.surface,
            border: `1px solid ${COLOR.borderStrong || COLOR.border}`,
            borderRadius: RADIUS.lg,
            boxShadow: "0 24px 70px rgba(0, 0, 0, 0.20)",
          }}
        >
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              padding: `0 ${SPACE.small} ${SPACE.comp}`,
              borderBottom: `1px solid ${COLOR.border}`,
            }}
          >
            <div>
              <div style={{ fontSize: TYPE.caption.size, color: COLOR.textMuted, letterSpacing: "0.08em" }}>{s.index}</div>
              <div style={{ marginTop: SPACE.xs, fontFamily: TYPE.fontData, fontWeight: 700, color: COLOR.textPrimary }}>{s.spot}</div>
            </div>
            <div style={{ textAlign: "right" }}>
              <div style={{ fontSize: TYPE.caption.size, color: COLOR.textMuted }}>MARKET STATE</div>
              <div style={{ marginTop: SPACE.xs, fontFamily: TYPE.fontDataSmall, fontWeight: 700, color: COLOR.info }}>{s.regime}</div>
            </div>
          </div>

          <div
            style={{
              display: "grid",
              gridTemplateColumns: isMobile ? "1fr 1fr" : "repeat(2, 1fr)",
              gap: SPACE.small,
              paddingTop: SPACE.comp,
            }}
          >
            <HeroSignal label="CALL OI" value={s.callOi} detail={`Concentration ${s.callConcentration}`} />
            <HeroSignal label="PUT OI" value={s.putOi} detail={`Concentration ${s.putConcentration}`} />
            <HeroSignal label="GEX" value={s.gex} detail="Structure context" emphasis={COLOR.strategy} />
            <HeroSignal label="ATM IV" value={s.atmIv} detail="Implied volatility" />
          </div>

          <div
            style={{
              marginTop: SPACE.small,
              padding: `${SPACE.comp} ${SPACE.comp}`,
              border: `1px solid ${COLOR.border}`,
              borderRadius: RADIUS.md,
              background: COLOR.baseElevated,
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", gap: SPACE.comp }}>
              <span style={{ fontSize: TYPE.caption.size, color: COLOR.textMuted }}>GAMMA FLIP</span>
              <span style={{ fontFamily: TYPE.fontDataSmall, color: COLOR.textPrimary }}>{s.gammaFlip}</span>
            </div>
            <div style={{ display: "flex", justifyContent: "space-between", gap: SPACE.comp, marginTop: SPACE.small }}>
              <span style={{ fontSize: TYPE.caption.size, color: COLOR.textMuted }}>POSITIONING</span>
              <span style={{ fontFamily: TYPE.fontDataSmall, color: COLOR.info }}>{s.positioning}</span>
            </div>
          </div>

          <div style={{ marginTop: SPACE.comp, display: "flex", alignItems: "center" }}>
            <DemoLabel />
          </div>
        </div>
      </div>

      <div
        style={{
          position: "relative",
          maxWidth: 1200,
          margin: "0 auto",
          padding: `0 ${SPACE.compLg} ${SPACE.compLg}`,
        }}
      >
        <div
          style={{
            display: "grid",
            gridTemplateColumns: isMobile ? "1fr" : "repeat(3, 1fr)",
            gap: SPACE.small,
          }}
        >
          <div style={{ padding: SPACE.comp, borderTop: `1px solid ${COLOR.border}` }}>
            <div style={{ color: COLOR.textPrimary, fontWeight: 700 }}>From data</div>
            <div style={{ marginTop: SPACE.xs, color: COLOR.textMuted, fontSize: TYPE.caption.size }}>Option chain, OI, IV and Greeks.</div>
          </div>
          <div style={{ padding: SPACE.comp, borderTop: `1px solid ${COLOR.border}` }}>
            <div style={{ color: COLOR.textPrimary, fontWeight: 700 }}>To context</div>
            <div style={{ marginTop: SPACE.xs, color: COLOR.textMuted, fontSize: TYPE.caption.size }}>Market state and positioning structure.</div>
          </div>
          <div style={{ padding: SPACE.comp, borderTop: `1px solid ${COLOR.border}` }}>
            <div style={{ color: COLOR.textPrimary, fontWeight: 700 }}>To decisions</div>
            <div style={{ marginTop: SPACE.xs, color: COLOR.textMuted, fontSize: TYPE.caption.size }}>Strategy, payoff, risk and paper execution.</div>
          </div>
        </div>
      </div>
    </header>
  );
}
