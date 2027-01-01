"use client";
/**
 * Status presentation primitives for the authenticated app.
 *
 * A status pill always carries a text label plus a small dot/icon — colour is
 * never the only cue (spec §7.1 / §11). Pills never invent a state: callers
 * pass the already-normalized value from its authoritative source.
 */
import { C } from "@/lib/ui";
import Icon from "./NavIcons";

const TONE = {
  positive: { color: C.green, bg: C.positiveDim, border: "rgba(76,175,125,0.30)" },
  negative: { color: C.red, bg: C.negativeDim, border: "rgba(228,90,90,0.30)" },
  warning: { color: C.warning, bg: C.warningDim, border: "rgba(245,158,11,0.30)" },
  info: { color: C.info, bg: C.infoDim, border: "rgba(34,211,238,0.30)" },
  intelligence: { color: C.intelligence, bg: C.intelligenceDim, border: "rgba(167,139,250,0.30)" },
  gold: { color: C.gold, bg: C.strategyDim, border: "rgba(201,161,90,0.30)" },
  neutral: { color: C.muted, bg: "rgba(163,171,190,0.10)", border: C.border },
};

export function StatusPill({ tone = "neutral", label, icon, dot = true, title, size = 10 }) {
  const t = TONE[tone] || TONE.neutral;
  return (
    <span
      role="status"
      title={title}
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 6,
        fontSize: size,
        fontWeight: 700,
        letterSpacing: 0.8,
        textTransform: "uppercase",
        color: t.color,
        background: t.bg,
        border: `1px solid ${t.border}`,
        borderRadius: 999,
        padding: "3px 10px",
        lineHeight: 1.4,
        whiteSpace: "nowrap",
      }}
    >
      {icon ? (
        <Icon name={icon} size={12} color={t.color} strokeWidth={2} />
      ) : dot ? (
        <span
          aria-hidden="true"
          style={{ width: 6, height: 6, borderRadius: 3, background: t.color, flexShrink: 0 }}
        />
      ) : null}
      {label}
    </span>
  );
}

/** Map the normalized market-status value ("open"/"closed"/"unknown") to a pill tone. */
export function marketTone(status) {
  if (status === "open") return "positive";
  if (status === "closed") return "negative";
  return "warning";
}

export function marketLabel(status) {
  if (status === "open") return "MARKET OPEN";
  if (status === "closed") return "MARKET CLOSED";
  return "MARKET UNKNOWN";
}

/** Broker connection state → pill tone. Never derived from platform identity. */
export function brokerTone(state) {
  if (state === "connected") return "positive";
  if (state === "expired" || state === "error") return "negative";
  if (state === "not_connected") return "warning";
  return "neutral";
}

export function brokerLabel(state) {
  if (state === "connected") return "Connected";
  if (state === "expired") return "Expired";
  if (state === "error") return "Error";
  if (state === "not_connected") return "Not connected";
  return "Unknown";
}

export { TONE as STATUS_TONE };
