// =============================================================================
// Market State Console — Premium financial intelligence presentation
// Data → Relationship → Interpretation
// =============================================================================
"use client";
import React from "react";
import { COLOR, TYPE, SPACE, RADIUS } from "@/components/public/tokens";
import { DemoLabel } from "@/components/public/truth";
import { useIsMobile } from "@/lib/ui";
import { MARKET_STATE_SCENARIO } from "./landingScenarios";

// Bearish, elevated-volatility illustrative scenario — deliberately distinct
// from the hero and strategy snapshots. Every value is fictional.
const GAMMA_MARK_COLOR = {
  spot: COLOR.textPrimary,
  flip: COLOR.strategy,
};

export default function SignalMetricOverview() {
  const isMobile = useIsMobile();

  return (
    <div
      style={{
        background: COLOR.surface,
        border: `1px solid ${COLOR.border}`,
        borderRadius: RADIUS.xl,
        padding: isMobile ? SPACE.card : SPACE.cardLg,
        display: "flex",
        flexDirection: "column",
        gap: SPACE.cardLg,
      }}
    >
      {/* ═══ DOMINANT MARKET STATE ═══ */}
      <div>
        <div
          style={{
            fontSize: TYPE.caption.size,
            fontWeight: 600,
            letterSpacing: "0.08em",
            color: COLOR.textFaint,
            textTransform: "uppercase",
            marginBottom: SPACE.comp,
          }}
        >
          Market State
        </div>
        <div
          style={{
            display: "flex",
            alignItems: "baseline",
            gap: SPACE.comp,
            marginBottom: SPACE.small,
          }}
        >
          <span
            style={{
              fontSize: "clamp(1.75rem, 3vw, 2.25rem)",
              fontWeight: 700,
              color: COLOR.textPrimary,
              fontFamily: TYPE.fontData,
              letterSpacing: "-0.02em",
              lineHeight: 1,
            }}
          >
            {MARKET_STATE_SCENARIO.regime}
          </span>
          <span
            style={{
              fontSize: TYPE.bodySmall.size,
              color: COLOR.textMuted,
              fontFamily: TYPE.fontData,
            }}
          >
            strength {MARKET_STATE_SCENARIO.strength}/100
          </span>
        </div>
        {/* Spectrum */}
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: SPACE.small,
          }}
        >
          <span
            style={{
              fontSize: "0.625rem",
              color: COLOR.textFaint,
              fontFamily: TYPE.fontData,
              letterSpacing: "0.04em",
            }}
          >
            BEARISH
          </span>
          <div
            style={{
              flex: 1,
              height: 2,
              background: `linear-gradient(to right, ${COLOR.textFaint}, ${COLOR.strategy}, ${COLOR.textFaint})`,
              position: "relative",
            }}
          >
            <div
              style={{
                position: "absolute",
                left: `${MARKET_STATE_SCENARIO.strength}%`,
                top: "50%",
                transform: "translate(-50%, -50%)",
                width: 10,
                height: 10,
                borderRadius: "50%",
                background: COLOR.strategy,
                border: `2px solid ${COLOR.surface}`,
              }}
            />
          </div>
          <span
            style={{
              fontSize: "0.625rem",
              color: COLOR.textFaint,
              fontFamily: TYPE.fontData,
              letterSpacing: "0.04em",
            }}
          >
            BULLISH
          </span>
        </div>
      </div>

      {/* Divider */}
      <div style={{ height: 1, background: COLOR.borderSubtle }} />

      {/* ═══ MARKET STRUCTURE ═══ */}
      <div>
        <div
          style={{
            fontSize: TYPE.caption.size,
            fontWeight: 600,
            letterSpacing: "0.08em",
            color: COLOR.textFaint,
            textTransform: "uppercase",
            marginBottom: SPACE.comp,
          }}
        >
          Market Structure
        </div>
        <div
          style={{
            display: "grid",
            gridTemplateColumns: isMobile ? "repeat(2, 1fr)" : "repeat(4, 1fr)",
            gap: 0,
          }}
        >
          {[
            { label: "CALL OI", value: MARKET_STATE_SCENARIO.callOi },
            { label: "PUT OI", value: MARKET_STATE_SCENARIO.putOi },
            { label: "PCR", value: MARKET_STATE_SCENARIO.pcr },
            { label: "OI IMBALANCE", value: MARKET_STATE_SCENARIO.oiImbalance, note: MARKET_STATE_SCENARIO.oiBias },
          ].map((m, i) => (
            <div
              key={m.label}
              style={{
                padding: SPACE.comp,
                borderRight: i < 3 ? `1px solid ${COLOR.borderSubtle}` : "none",
                borderRightWidth: isMobile && i % 2 === 1 ? 0 : undefined,
              }}
            >
              <div
                style={{
                  fontSize: "0.625rem",
                  fontWeight: 600,
                  letterSpacing: "0.06em",
                  color: COLOR.textFaint,
                  marginBottom: SPACE.xs,
                }}
              >
                {m.label}
              </div>
              <div
                style={{
                  fontSize: "1.125rem",
                  fontWeight: 700,
                  color: COLOR.textPrimary,
                  fontFamily: TYPE.fontData,
                }}
              >
                {m.value}
              </div>
              {m.note && (
                <div style={{ marginTop: SPACE.xs, fontSize: "0.625rem", color: COLOR.textMuted }}>
                  {m.note}
                </div>
              )}
            </div>
          ))}
        </div>
      </div>

      {/* ═══ VOLATILITY REGIME ═══ */}
      <div>
        <div
          style={{
            fontSize: TYPE.caption.size,
            fontWeight: 600,
            letterSpacing: "0.08em",
            color: COLOR.textFaint,
            textTransform: "uppercase",
            marginBottom: SPACE.comp,
          }}
        >
          Volatility Regime
        </div>
        <div
          style={{
            display: "flex",
            gap: SPACE.cardLg,
            flexWrap: "wrap",
            marginBottom: SPACE.comp,
          }}
        >
          <div>
            <div
              style={{
                fontSize: "0.625rem",
                fontWeight: 600,
                letterSpacing: "0.06em",
                color: COLOR.textFaint,
                marginBottom: SPACE.xs,
              }}
            >
              ATM IV
            </div>
            <div
              style={{
                fontSize: "1rem",
                fontWeight: 700,
                color: COLOR.textPrimary,
                fontFamily: TYPE.fontData,
              }}
            >
              {MARKET_STATE_SCENARIO.atmIv}
            </div>
          </div>
          <div>
            <div
              style={{
                fontSize: "0.625rem",
                fontWeight: 600,
                letterSpacing: "0.06em",
                color: COLOR.textFaint,
                marginBottom: SPACE.xs,
              }}
            >
              INDIA VIX
            </div>
            <div
              style={{
                fontSize: "1rem",
                fontWeight: 700,
                color: COLOR.textPrimary,
                fontFamily: TYPE.fontData,
              }}
            >
              {MARKET_STATE_SCENARIO.indiaVix}
            </div>
          </div>
          <div>
            <div
              style={{
                fontSize: "0.625rem",
                fontWeight: 600,
                letterSpacing: "0.06em",
                color: COLOR.textFaint,
                marginBottom: SPACE.xs,
              }}
            >
              IV REGIME
            </div>
            <div
              style={{
                fontSize: "1rem",
                fontWeight: 700,
                color: COLOR.textPrimary,
                fontFamily: TYPE.fontData,
              }}
            >
              {MARKET_STATE_SCENARIO.ivRegime}
            </div>
          </div>
        </div>
        {/* Volatility scale */}
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: SPACE.small,
          }}
        >
          <span
            style={{
              fontSize: "0.625rem",
              color: COLOR.textFaint,
              fontFamily: TYPE.fontData,
              letterSpacing: "0.04em",
            }}
          >
            LOW
          </span>
          <div
            style={{
              flex: 1,
              height: 2,
              background: `linear-gradient(to right, ${COLOR.textFaint}, ${COLOR.strategy}, ${COLOR.textFaint})`,
              position: "relative",
            }}
          >
            <div
              style={{
                position: "absolute",
                left: `${MARKET_STATE_SCENARIO.ivMarker}%`,
                top: "50%",
                transform: "translate(-50%, -50%)",
                width: 8,
                height: 8,
                borderRadius: "50%",
                background: COLOR.strategy,
                border: `2px solid ${COLOR.surface}`,
              }}
            />
          </div>
          <span
            style={{
              fontSize: "0.625rem",
              color: COLOR.textFaint,
              fontFamily: TYPE.fontData,
              letterSpacing: "0.04em",
            }}
          >
            HIGH
          </span>
        </div>
      </div>

      {/* ═══ GAMMA / POSITIONING ═══ */}
      <div>
        <div
          style={{
            fontSize: TYPE.caption.size,
            fontWeight: 600,
            letterSpacing: "0.08em",
            color: COLOR.textFaint,
            textTransform: "uppercase",
            marginBottom: SPACE.comp,
          }}
        >
          Gamma & Positioning
        </div>
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: SPACE.small,
            flexWrap: "wrap",
            fontFamily: TYPE.fontData,
            fontSize: "0.875rem",
            color: COLOR.textMuted,
          }}
        >
          {(MARKET_STATE_SCENARIO.gammaScale || []).map((mark, index) => {
            const isSpot = mark.kind === "spot";
            const isFlip = mark.kind === "flip";
            return (
              <React.Fragment key={mark.label}>
                {index > 0 && <span aria-hidden="true" style={{ display: "inline-block", width: 40, height: 1, background: COLOR.border, flexShrink: 0 }} />}
                {isSpot && (
                  <span
                    style={{
                      width: 8,
                      height: 8,
                      borderRadius: "50%",
                      background: COLOR.textPrimary,
                      display: "inline-block",
                    }}
                  />
                )}
                <span
                  style={{
                    color: GAMMA_MARK_COLOR[mark.kind] || COLOR.textMuted,
                    fontWeight: isSpot || isFlip ? 700 : 400,
                  }}
                >
                  {mark.label}
                </span>
              </React.Fragment>
            );
          })}
        </div>
        <div
          style={{
            display: "flex",
            gap: SPACE.comp,
            flexWrap: "wrap",
            marginTop: SPACE.xs,
            fontFamily: TYPE.fontData,
            fontSize: "0.625rem",
            color: COLOR.textMuted,
            letterSpacing: "0.04em",
          }}
        >
          <span style={{ color: COLOR.textPrimary }}>● SPOT {MARKET_STATE_SCENARIO.spot}</span>
          <span style={{ color: COLOR.strategy }}>GAMMA FLIP {MARKET_STATE_SCENARIO.gammaFlip}</span>
        </div>
      </div>

      {/* Divider */}
      <div style={{ height: 1, background: COLOR.borderSubtle }} />

      {/* ═══ MARKET READ ═══ */}
      <div>
        <div
          style={{
            fontSize: TYPE.caption.size,
            fontWeight: 600,
            letterSpacing: "0.08em",
            color: COLOR.textFaint,
            textTransform: "uppercase",
            marginBottom: SPACE.small,
          }}
        >
          Market Read
        </div>
        <p
          style={{
            fontSize: TYPE.bodySmall.size,
            color: COLOR.textSecondary,
            lineHeight: 1.65,
            margin: 0,
          }}
        >
          {MARKET_STATE_SCENARIO.read}
        </p>
      </div>

      {/* ═══ DECISION CONTEXT ═══ */}
      <div>
        <div
          style={{
            fontSize: TYPE.caption.size,
            fontWeight: 600,
            letterSpacing: "0.08em",
            color: COLOR.textFaint,
            textTransform: "uppercase",
            marginBottom: SPACE.comp,
          }}
        >
          Decision Context
        </div>
        <div
          style={{
            display: "grid",
            gridTemplateColumns: isMobile ? "repeat(2, 1fr)" : "repeat(4, 1fr)",
            gap: SPACE.comp,
          }}
        >
          {[
            { label: "DIRECTION", value: MARKET_STATE_SCENARIO.direction },
            { label: "VOLATILITY", value: MARKET_STATE_SCENARIO.volatility },
            { label: "POSITIONING", value: MARKET_STATE_SCENARIO.positioning },
            { label: "RISK", value: MARKET_STATE_SCENARIO.risk },
          ].map((d) => (
            <div
              key={d.label}
              style={{
                padding: `${SPACE.small} ${SPACE.comp}`,
                background: COLOR.baseElevated,
                border: `1px solid ${COLOR.borderSubtle}`,
                borderRadius: RADIUS.sm,
              }}
            >
              <div
                style={{
                  fontSize: "0.5625rem",
                  fontWeight: 600,
                  letterSpacing: "0.08em",
                  color: COLOR.textFaint,
                  marginBottom: SPACE.xs,
                }}
              >
                {d.label}
              </div>
              <div
                style={{
                  fontSize: "0.8125rem",
                  fontWeight: 700,
                  color: COLOR.textPrimary,
                  fontFamily: TYPE.fontData,
                }}
              >
                {d.value}
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* ═══ GREEKS ═══ */}
      <div>
        <div
          style={{
            fontSize: TYPE.caption.size,
            fontWeight: 600,
            letterSpacing: "0.08em",
            color: COLOR.textFaint,
            textTransform: "uppercase",
            marginBottom: SPACE.comp,
          }}
        >
          Greeks
        </div>
        <div
          style={{
            display: "grid",
            gridTemplateColumns: isMobile ? "repeat(2, 1fr)" : "repeat(4, 1fr)",
            gap: SPACE.comp,
          }}
        >
          {(MARKET_STATE_SCENARIO.greeks || []).map((g) => (
            <div key={g.name}>
              <div
                style={{
                  fontSize: "0.625rem",
                  fontWeight: 600,
                  letterSpacing: "0.06em",
                  color: COLOR.textFaint,
                  marginBottom: SPACE.xs,
                }}
              >
                {g.name}
              </div>
              <div
                style={{
                  fontSize: "1rem",
                  fontWeight: 700,
                  color: COLOR.textPrimary,
                  fontFamily: TYPE.fontData,
                }}
              >
                {g.value}
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* Demo label */}
      <div style={{ textAlign: "center", paddingTop: SPACE.small }}>
        <DemoLabel style={{ fontSize: "0.625rem" }} />
      </div>
    </div>
  );
}
