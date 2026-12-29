"use client";
/**
 * Shared accessible tab bar for the authenticated app.
 *
 * One implementation for Market Explorer, Paper Desk and GEX Intelligence.
 * Uses the ARIA tablist pattern: each tab carries aria-selected, and when an
 * `idPrefix` is given the tab also points at its panel through aria-controls,
 * so the panel's aria-labelledby can point back at the tab.
 */
import { useRef } from "react";
import { C } from "@/lib/ui";

export default function TabBar({ label, tabs, active, onChange, idPrefix, compact = false }) {
  const tabRefs = useRef([]);
  const focusTab = (index) => {
    if (!tabs.length) return;
    const nextIndex = (index + tabs.length) % tabs.length;
    onChange(tabs[nextIndex].key);
    tabRefs.current[nextIndex]?.focus();
  };
  const handleKeyDown = (event, index) => {
    let nextIndex = null;
    if (event.key === "ArrowRight") nextIndex = index + 1;
    else if (event.key === "ArrowLeft") nextIndex = index - 1;
    else if (event.key === "Home") nextIndex = 0;
    else if (event.key === "End") nextIndex = tabs.length - 1;
    if (nextIndex == null) return;
    event.preventDefault();
    focusTab(nextIndex);
  };

  return (
    <div
      role="tablist"
      aria-label={label}
      style={{
        display: "flex",
        gap: 6,
        marginBottom: 16,
        flexWrap: "wrap",
        borderBottom: `1px solid ${C.border}`,
      }}
    >
      {tabs.map((tab, index) => {
        const isActive = active === tab.key;
        return (
          <button
            ref={(node) => { tabRefs.current[index] = node; }}
            tabIndex={isActive ? 0 : -1}
            onKeyDown={(event) => handleKeyDown(event, index)}
            key={tab.key}
            role="tab"
            type="button"
            id={idPrefix ? `${idPrefix}-tab-${tab.key}` : undefined}
            aria-selected={isActive}
            aria-controls={idPrefix ? `${idPrefix}-panel-${tab.key}` : undefined}
            onClick={() => onChange(tab.key)}
            style={{
              fontSize: compact ? 12.5 : 13,
              fontWeight: isActive ? 700 : 500,
              padding: compact ? "8px 13px" : "8px 14px",
              border: "none",
              borderBottom: `2px solid ${isActive ? C.gold : "transparent"}`,
              background: "transparent",
              color: isActive ? C.gold : C.muted,
              cursor: "pointer",
              fontFamily: "inherit",
              borderRadius: "6px 6px 0 0",
            }}
          >
            {tab.label}
          </button>
        );
      })}
    </div>
  );
}
