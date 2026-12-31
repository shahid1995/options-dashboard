// =============================================================================
// StrikeNova Public Home — Evidence & Trust Section
// =============================================================================
// Presentational component for trust clarification and transparency.
// Content sourced from EvidenceTrustContent.js (separated from logic).
// =============================================================================

"use client";

import React from "react";
import { Section, Container, FlexColumn } from "./layout";
import { SectionTitle } from "./truth";
import { LinkButton } from "./buttons";
import { COLOR, TYPE, SPACE, RADIUS } from "./tokens";
import { useIsMobile } from "@/lib/ui";
import { evidenceTrustContent } from "./EvidenceTrustContent";

export default function EvidenceTrustSection() {
  const isMobile = useIsMobile();

  return (
    <Section style={{ borderTop: `1px solid ${COLOR.border}` }}>
      <Container maxWidth={1100}>
        <SectionTitle
          eyebrow={evidenceTrustContent.eyebrow}
          title={evidenceTrustContent.title}
          subtitle={evidenceTrustContent.description}
        />

        <FlexColumn gap={SPACE.cardLg}>
          {/* Points Grid */}
          <div
            style={{
              display: "grid",
              gridTemplateColumns: isMobile ? "1fr" : "1fr 1fr",
              gap: SPACE.card,
            }}
          >
            {evidenceTrustContent.points.map((point, index) => (
              <div
                key={index}
                style={{
                  padding: SPACE.cardLg,
                  background: COLOR.surface,
                  borderRadius: RADIUS.lg,
                  border: `1px solid ${COLOR.border}`,
                }}
              >
                <h4
                  style={{
                    margin: `0 0 ${SPACE.small}`,
                    fontSize: TYPE.h4.size,
                    fontWeight: TYPE.h4.weight,
                    color: COLOR.textPrimary,
                    letterSpacing: TYPE.h4.letterSpacing,
                  }}
                >
                  {point.title}
                </h4>
                <p
                  style={{
                    margin: 0,
                    fontSize: TYPE.body.size,
                    lineHeight: TYPE.body.lineHeight,
                    color: COLOR.textSecondary,
                  }}
                >
                  {point.body}
                </p>
              </div>
            ))}
          </div>

          {/* Plain-language glossary for the options metrics used above */}
          <div data-testid="options-glossary">
            <h3
              style={{
                margin: `0 0 ${SPACE.small}`,
                fontSize: TYPE.h4.size,
                fontWeight: TYPE.h4.weight,
                color: COLOR.textPrimary,
                letterSpacing: TYPE.h4.letterSpacing,
              }}
            >
              {evidenceTrustContent.glossaryTitle}
            </h3>
            <p
              style={{
                margin: `0 0 ${SPACE.comp}`,
                color: COLOR.textMuted,
                fontSize: TYPE.body.size,
                lineHeight: TYPE.body.lineHeight,
              }}
            >
              {evidenceTrustContent.glossaryIntro}
            </p>
            <div
              style={{
                display: "grid",
                gridTemplateColumns: isMobile ? "1fr" : "repeat(auto-fit, minmax(240px, 1fr))",
                gap: SPACE.comp,
              }}
            >
              {evidenceTrustContent.glossary.map((item) => (
                <div
                  key={item.term}
                  style={{
                    padding: SPACE.card,
                    background: COLOR.surface,
                    borderRadius: RADIUS.lg,
                    border: `1px solid ${COLOR.border}`,
                  }}
                >
                  <h4
                    style={{
                      margin: 0,
                      fontSize: TYPE.h4.size,
                      fontWeight: TYPE.h4.weight,
                      color: COLOR.textPrimary,
                    }}
                  >
                    {item.term}
                  </h4>
                  <div
                    style={{
                      marginTop: SPACE.xs,
                      fontSize: TYPE.caption.size,
                      color: COLOR.strategy,
                      fontFamily: TYPE.fontData,
                    }}
                  >
                    {item.expansion}
                  </div>
                  <p
                    style={{
                      margin: `${SPACE.small} 0 0`,
                      color: COLOR.textSecondary,
                      fontSize: TYPE.bodySmall.size,
                      lineHeight: TYPE.bodySmall.lineHeight,
                    }}
                  >
                    {item.body}
                  </p>
                </div>
              ))}
            </div>
          </div>

          {/* Product purpose FAQ */}
          <div data-testid="landing-faq">
            <h3
              style={{
                margin: `0 0 ${SPACE.comp}`,
                fontSize: TYPE.h4.size,
                fontWeight: TYPE.h4.weight,
                color: COLOR.textPrimary,
                letterSpacing: TYPE.h4.letterSpacing,
              }}
            >
              {evidenceTrustContent.faqTitle}
            </h3>
            <div style={{ display: "grid", gap: SPACE.comp }}>
              {evidenceTrustContent.faqs.map((faq) => (
                <div
                  key={faq.question}
                  style={{
                    padding: SPACE.card,
                    background: COLOR.surface,
                    borderRadius: RADIUS.lg,
                    border: `1px solid ${COLOR.border}`,
                  }}
                >
                  <h4
                    style={{
                      margin: `0 0 ${SPACE.xs}`,
                      fontSize: TYPE.body.size,
                      fontWeight: TYPE.h4.weight,
                      color: COLOR.textPrimary,
                    }}
                  >
                    {faq.question}
                  </h4>
                  <p
                    style={{
                      margin: 0,
                      color: COLOR.textSecondary,
                      fontSize: TYPE.bodySmall.size,
                      lineHeight: TYPE.bodySmall.lineHeight,
                    }}
                  >
                    {faq.answer}
                  </p>
                </div>
              ))}
            </div>
          </div>

          {/* Disclaimer */}
          <p
            style={{
              fontSize: TYPE.bodySmall.size,
              lineHeight: TYPE.bodySmall.lineHeight,
              color: COLOR.textFaint,
              textAlign: "center",
              maxWidth: "60ch",
              margin: "0 auto",
            }}
          >
            {evidenceTrustContent.disclaimer}
          </p>

          {/* CTA */}
          <div style={{ textAlign: "center" }}>
            <LinkButton
              variant="secondary"
              size="md"
              href={evidenceTrustContent.ctaHref}
            >
              {evidenceTrustContent.ctaLabel} <span aria-hidden>→</span>
            </LinkButton>
          </div>
        </FlexColumn>
      </Container>
    </Section>
  );
}
