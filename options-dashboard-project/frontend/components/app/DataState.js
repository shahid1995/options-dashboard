"use client";
/**
 * Shared data-state primitives for the authenticated app (spec §9).
 *
 * Every data-backed panel must be able to say which state it is in:
 * loading / empty / blocked (disconnected) / partial / stale / unavailable /
 * error / session-expired. These components never invent values — they render
 * only what the caller passes and always explain the state in words.
 */
import { C, useIsMobile } from "@/lib/ui";
import Icon from "./NavIcons";

export function LoadingState({ message = "Loading…", compact = false }) {
  return (
    <div
      role="status"
      aria-live="polite"
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        gap: 10,
        padding: compact ? "20px 12px" : "40px 16px",
        color: C.muted,
        fontSize: 12.5,
      }}
    >
      <span
        aria-hidden="true"
        style={{
          width: 14,
          height: 14,
          borderRadius: 7,
          border: `2px solid ${C.border}`,
          borderTopColor: C.gold,
          animation: "sn-spin 0.8s linear infinite",
        }}
      />
      {message}
    </div>
  );
}

export function EmptyState({ title, message, action, icon = "strategies" }) {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        gap: 8,
        padding: "36px 16px",
        textAlign: "center",
        color: C.muted,
      }}
    >
      <Icon name={icon} size={22} color={C.faint} />
      <div style={{ fontSize: 13.5, fontWeight: 600, color: C.text }}>{title}</div>
      {message ? (
        <div style={{ fontSize: 12.5, color: C.muted, maxWidth: 380, lineHeight: 1.6 }}>{message}</div>
      ) : null}
      {action || null}
    </div>
  );
}

export function ErrorState({ message, onRetry, title = "Could not load this data" }) {
  return (
    <div
      role="alert"
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        gap: 8,
        padding: "32px 16px",
        textAlign: "center",
      }}
    >
      <Icon name="alert" size={22} color={C.negative} />
      <div style={{ fontSize: 13.5, fontWeight: 600, color: C.text }}>{title}</div>
      {message ? (
        <div style={{ fontSize: 12.5, color: C.muted, maxWidth: 420, lineHeight: 1.6 }}>{message}</div>
      ) : null}
      {onRetry ? (
        <button
          type="button"
          onClick={onRetry}
          style={{
            marginTop: 6,
            display: "inline-flex",
            alignItems: "center",
            gap: 6,
            fontSize: 12,
            fontWeight: 700,
            color: C.gold,
            background: C.strategyDim,
            border: `1px solid rgba(201,161,90,0.4)`,
            borderRadius: 6,
            padding: "6px 14px",
            cursor: "pointer",
            fontFamily: "inherit",
          }}
        >
          <Icon name="refresh" size={13} color={C.gold} />
          Retry
        </button>
      ) : null}
    </div>
  );
}

export function UnavailableState({ title = "Not available", message }) {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        gap: 6,
        padding: "28px 16px",
        textAlign: "center",
      }}
    >
      <div style={{ fontSize: 13, fontWeight: 600, color: C.muted }}>{title}</div>
      {message ? (
        <div style={{ fontSize: 12, color: C.faint, maxWidth: 420, lineHeight: 1.6 }}>{message}</div>
      ) : null}
    </div>
  );
}

/** Inline banner for a stale/last-known state. Never claims "LIVE". */
export function StaleBanner({ children }) {
  return (
    <div
      role="status"
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        padding: "8px 12px",
        borderRadius: 8,
        border: `1px solid rgba(245,158,11,0.35)`,
        background: C.warningDim,
        color: C.warning,
        fontSize: 12,
        lineHeight: 1.5,
      }}
    >
      <Icon name="alert" size={14} color={C.warning} />
      <span>{children}</span>
    </div>
  );
}

/** One-line "signed in, but this needs a connection" block — never implies logout. */
export function NeedsConnection({ title, message, actionLabel, onAction, href }) {
  const isMobile = useIsMobile();
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        gap: 10,
        padding: isMobile ? "28px 12px" : "44px 16px",
        textAlign: "center",
      }}
    >
      <Icon name="connections" size={24} color={C.gold} />
      <div style={{ fontSize: 15, fontWeight: 700, color: C.text }}>{title}</div>
      <div style={{ fontSize: 12.5, color: C.muted, maxWidth: 420, lineHeight: 1.65 }}>{message}</div>
      {actionLabel && (href || onAction) ? (
        <a
          href={href || undefined}
          onClick={onAction || undefined}
          style={{
            marginTop: 4,
            display: "inline-flex",
            alignItems: "center",
            gap: 8,
            fontSize: 12.5,
            fontWeight: 700,
            color: "#0B0E14",
            background: C.gold,
            borderRadius: 8,
            padding: "9px 18px",
            textDecoration: "none",
            cursor: "pointer",
          }}
        >
          {actionLabel}
        </a>
      ) : null}
    </div>
  );
}

/** Dismissible toast/notice row used for transient confirmations. */
export function Notice({ tone = "gold", children, onDismiss, icon = "check" }) {
  const color =
    tone === "negative" ? C.negative : tone === "positive" ? C.green : tone === "info" ? C.info : C.gold;
  const bg =
    tone === "negative"
      ? C.negativeDim
      : tone === "positive"
        ? C.positiveDim
        : tone === "info"
          ? C.infoDim
          : C.strategyDim;
  return (
    <div
      role="status"
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        padding: "8px 12px",
        borderRadius: 8,
        border: `1px solid ${color}55`,
        background: bg,
        color: C.text,
        fontSize: 12,
        lineHeight: 1.5,
      }}
    >
      <Icon name={icon} size={14} color={color} />
      <span style={{ flex: 1 }}>{children}</span>
      {onDismiss ? (
        <button
          type="button"
          onClick={onDismiss}
          aria-label="Dismiss"
          style={{
            background: "none",
            border: "none",
            color: C.muted,
            cursor: "pointer",
            display: "flex",
            padding: 2,
          }}
        >
          <Icon name="close" size={13} color={C.muted} />
        </button>
      ) : null}
    </div>
  );
}
