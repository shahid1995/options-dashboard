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
