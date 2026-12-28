"use client";
/**
 * Consistent page header for authenticated screens (spec §5.1).
 *
 * Breadcrumb (optional) → title → one-line purpose → contextual primary action.
 * Uses the canonical type sizes: page title 24–30px, purpose 13–14px.
 */
import { C } from "@/lib/ui";

export function Breadcrumb({ items = [] }) {
  if (!items.length) return null;
  return (
    <nav aria-label="Breadcrumb" style={{ marginBottom: 6 }}>
      <ol
        style={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          gap: 6,
          margin: 0,
          padding: 0,
          listStyle: "none",
          fontSize: 11.5,
          color: C.faint,
        }}
      >
        {items.map((item, i) => {
          const last = i === items.length - 1;
          return (
            <li key={`${item.label}-${i}`} style={{ display: "flex", alignItems: "center", gap: 6 }}>
              {last || !item.href ? (
                <span aria-current={last ? "page" : undefined} style={{ color: last ? C.muted : C.faint }}>
                  {item.label}
                </span>
              ) : (
                <a href={item.href} style={{ color: C.faint, textDecoration: "none" }}>
                  {item.label}
                </a>
              )}
              {!last ? (
                <span aria-hidden="true" style={{ color: C.borderStrong }}>
                  /
                </span>
              ) : null}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}

export default function PageHeader({ eyebrow, title, purpose, breadcrumb = [], actions, isMobile = false }) {
  return (
    <header style={{ marginBottom: 16 }}>
      <Breadcrumb items={breadcrumb} />
      <div
        style={{
          display: "flex",
          alignItems: isMobile ? "flex-start" : "flex-end",
          justifyContent: "space-between",
          gap: 12,
          flexWrap: "wrap",
          flexDirection: isMobile ? "column" : "row",
        }}
      >
        <div style={{ minWidth: 0 }}>
          {eyebrow ? (
            <div
              style={{
                fontSize: 10.5,
                fontWeight: 700,
                letterSpacing: 1.2,
                textTransform: "uppercase",
                color: C.gold,
                marginBottom: 4,
              }}
            >
              {eyebrow}
            </div>
          ) : null}
          <h1
            style={{
              fontSize: isMobile ? 22 : 26,
              fontWeight: 800,
              letterSpacing: -0.4,
              margin: 0,
              color: C.text,
              lineHeight: 1.15,
            }}
          >
            {title}
          </h1>
          {purpose ? (
            <p style={{ fontSize: 13, color: C.muted, margin: "6px 0 0", lineHeight: 1.55 }}>{purpose}</p>
          ) : null}
        </div>
        {actions ? (
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>{actions}</div>
        ) : null}
      </div>
    </header>
  );
}
