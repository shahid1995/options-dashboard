"use client";

import React from "react";
import { C } from "@/lib/ui";

export function filterSelectStyle(isMobile) {
  return {
    fontSize: 11,
    padding: "4px 8px",
    borderRadius: 4,
    border: `1px solid ${C.border}`,
    background: C.surface,
    color: C.text,
    cursor: "pointer",
    minWidth: isMobile ? 80 : 100,
  };
}

export function FilterRow({ children }) {
  return (
    <div
      style={{
        display: "flex",
        gap: 8,
        marginBottom: 12,
        flexWrap: "wrap",
        alignItems: "center",
      }}
    >
      <span style={{ fontSize: 10, color: C.faint, letterSpacing: 0.5 }}>FILTERS</span>
      {children}
    </div>
  );
}

export function DetailSection({ title, children }) {
  return (
    <div style={{ marginBottom: 12 }}>
      <div
        style={{
          fontSize: 10,
          fontWeight: 700,
          color: C.gold,
          letterSpacing: 1,
          marginBottom: 6,
          paddingBottom: 4,
          borderBottom: `1px solid ${C.border}`,
        }}
      >
        {title}
      </div>
      <div style={{ display: "flex", gap: 16, flexWrap: "wrap" }}>{children}</div>
    </div>
  );
}

export function DetailItem({ label, value, color, mono }) {
  return (
    <div>
      <div style={{ fontSize: 9, color: C.faint, letterSpacing: 0.5, marginBottom: 2 }}>
        {label}
      </div>
      <div
        style={{
          fontSize: 11.5,
          fontWeight: 500,
          color: color || C.text,
          fontFamily: mono ? "monospace" : "inherit",
        }}
      >
        {value}
      </div>
    </div>
  );
}
