"use client";
import { useState, useEffect, useCallback, useMemo } from "react";
import { usePathname } from "next/navigation";
import { C, useIsMobile } from "@/lib/ui";
import { MarketStatusProvider, useMarketStatus } from "./MarketStatusProvider";
import Icon from "./app/NavIcons";
import { StatusPill, marketLabel, marketTone } from "./app/StatusPill";

// Kept as a public re-export; the implementation lives in lib/marketStatus.
export { normalizeMarketStatus } from "@/lib/marketStatus";

/**
 * StrikeNova application shell.
 *
 * Grouped sidebar navigation, a global top bar with independent status
 * indicators, and a mobile bottom navigation bar. The market-session indicator
 * reads the single authoritative provider (`MarketStatusProvider`) — it never
 * infers open/closed from the browser clock.
 */
// One source of truth for the authenticated destinations. The grouped sidebar,
// the mobile bottom bar and the route-to-nav-key map are all derived from this
// list, so a destination cannot drift between the three.
const NAV_ITEMS = [
  { key: "dashboard", href: "/dashboard", label: "Home", icon: "home", section: "Workspace", mobile: "Home" },
  { key: "market", href: "/market", label: "Market Explorer", icon: "market", section: "Workspace", mobile: "Markets" },
  { key: "gex", href: "/gex", label: "GEX Intelligence", icon: "gex", section: "Workspace" },
  { key: "paper", href: "/paper", label: "Strategy Lab", icon: "lab", section: "Strategy Workspace", mobile: "Strategy" },
  { key: "strategies", href: "/strategies", label: "My Strategies", icon: "strategies", section: "Strategy Workspace" },
  { key: "paper-desk", href: "/paper-desk", label: "Paper Desk", icon: "desk", section: "Paper Trading", mobile: "Desk" },
  { key: "portfolio", href: "/portfolio", label: "Performance Centre", icon: "performance", section: "Paper Trading" },
  { key: "brokers", href: "/brokers", label: "Connections", icon: "connections", section: "Account" },
  { key: "settings", href: "/settings", label: "Settings", icon: "settings", section: "Account", mobile: "Account" },
];

const SECTION_ORDER = ["Workspace", "Strategy Workspace", "Paper Trading", "Account"];

export const NAV_SECTIONS = SECTION_ORDER.map((label) => ({
  label,
  items: NAV_ITEMS.filter((item) => item.section === label).map((item) => ({
    key: item.key,
    href: item.href,
    label: item.label,
    icon: item.icon,
  })),
}));

/** Mobile bottom navigation: five primary destinations (spec 5.4). */
const MOBILE_NAV = NAV_ITEMS.filter((item) => item.mobile).map((item) => ({
  key: item.key,
  href: item.href,
  icon: item.icon,
  label: item.mobile,
}));

/**
 * Route -> nav key. Derived from the destinations above, plus the legacy paths
 * that redirect into Paper Desk subviews. The compatibility link
 * `/dashboard?view=chain` resolves to the market explorer.
 */
const ROUTE_KEY_MAP = {
  ...Object.fromEntries(NAV_ITEMS.map((item) => [item.href, item.key])),
  "/positions": "paper-desk",
  "/orders": "paper-desk",
  "/activity": "paper-desk",
};
export function getActiveKey(pathname) {
  if (!pathname) return "dashboard";
  if (ROUTE_KEY_MAP[pathname]) return ROUTE_KEY_MAP[pathname];
  for (const [route, key] of Object.entries(ROUTE_KEY_MAP)) {
    if (pathname.startsWith(route + "/")) return key;
  }
  return "dashboard";
}

/** Short "session checked at" label from the provider payload, never a guess. */
function sessionCheckedLabel(checkedAt) {
  if (!checkedAt) return null;
  const d = new Date(checkedAt);
  if (Number.isNaN(d.getTime())) return null;
  return d.toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" });
}

/* ---------- Top bar ---------- */

function TopBar({ executionMode, sidebarOpen, onToggleSidebar, authUser, onLogout, isMobile }) {
  const { status: marketStatus, marketStatus: payload } = useMarketStatus();
  const checked = sessionCheckedLabel(payload?.checkedAt);

  return (
    <header
      style={{
        position: "fixed",
        top: 0,
        left: 0,
        right: 0,
        height: 56,
        background: C.baseElevated,
        borderBottom: `1px solid ${C.border}`,
        display: "flex",
        alignItems: "center",
        padding: isMobile ? "0 10px" : "0 16px",
        gap: isMobile ? 8 : 14,
        zIndex: 100,
      }}
    >
      <button
        type="button"
        onClick={onToggleSidebar}
        aria-label={sidebarOpen ? "Close navigation" : "Open navigation"}
        aria-expanded={sidebarOpen}
        style={{
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          width: 34,
          height: 34,
          background: "none",
          border: `1px solid ${C.border}`,
          borderRadius: 8,
          color: C.muted,
          cursor: "pointer",
        }}
      >
        <Icon name={sidebarOpen ? "close" : "menu"} size={17} color={C.muted} />
      </button>

      <a
        href="/dashboard"
        style={{
          display: "flex",
          alignItems: "center",
          gap: 8,
          textDecoration: "none",
          whiteSpace: "nowrap",
        }}
      >
        <span
          aria-hidden="true"
          style={{
            width: 8,
            height: 8,
            borderRadius: 2,
            background: C.gold,
            boxShadow: `0 0 10px ${C.strategyGlow}`,
          }}
        />
        <span
          style={{
            fontSize: 15,
            fontWeight: 800,
            color: C.text,
            letterSpacing: 0.2,
          }}
        >
          StrikeNova
        </span>
      </a>

      {/* Execution mode: PAPER only, never LIVE in this scope. */}
      <StatusPill tone="gold" label={executionMode} icon="desk" title="Paper mode — simulated, no broker orders" />

      {!isMobile && (
        <span style={{ fontSize: 11, color: C.faint, whiteSpace: "nowrap" }}>
          Simulated — no broker orders
        </span>
      )}

      <div style={{ flex: 1 }} />

      {/* Market session: authoritative provider only. */}
      <StatusPill
        tone={marketTone(marketStatus)}
        label={marketLabel(marketStatus)}
        title={
          payload?.message ||
          (marketStatus === "unknown"
            ? "Market status could not be verified with the server."
            : undefined)
        }
      />

      {/* Data freshness: the provider's own check timestamp when present. */}
      {!isMobile && (
        <span
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 6,
            fontSize: 11,
            color: C.muted,
            whiteSpace: "nowrap",
          }}
          title={checked ? "Market status last checked" : "No session check recorded yet"}
        >
          <Icon name="refresh" size={12} color={C.faint} />
          {checked ? `Checked ${checked}` : "Not checked"}
        </span>
      )}

      <a
        href="/paper-desk?tab=orders"
        aria-label="Notifications"
        style={{
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          width: 34,
          height: 34,
          borderRadius: 8,
          border: `1px solid ${C.border}`,
          color: C.muted,
          textDecoration: "none",
        }}
      >
        <Icon name="bell" size={16} color={C.muted} />
      </a>

      {authUser ? (
        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          <a
            href="/settings"
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 6,
              fontSize: 12,
              fontWeight: 600,
              color: C.text,
              textDecoration: "none",
              padding: "5px 10px",
              borderRadius: 8,
              border: `1px solid ${C.border}`,
              background: C.surface,
              maxWidth: isMobile ? 96 : 190,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            <Icon name="user" size={14} color={C.muted} />
            <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
              {authUser.display_name || authUser.email || "Account"}
            </span>
          </a>
          {!isMobile && (
            <button
              type="button"
              onClick={onLogout}
              aria-label="Sign out"
              title="Sign out"
              style={{
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                width: 32,
                height: 32,
                background: "none",
                border: `1px solid ${C.border}`,
                borderRadius: 8,
                color: C.muted,
                cursor: "pointer",
              }}
            >
              <Icon name="logout" size={15} color={C.muted} />
            </button>
          )}
        </div>
      ) : (
        <a
          href="/settings"
          style={{
            fontSize: 12,
            fontWeight: 700,
            color: C.gold,
            textDecoration: "none",
            padding: "5px 12px",
            borderRadius: 8,
            border: `1px solid rgba(201,161,90,0.4)`,
          }}
        >
          Sign In
        </a>
      )}
    </header>
  );
}

/* ---------- Sidebar ---------- */

function Sidebar({ activeKey, isMobile, isOpen, onClose }) {
  const width = isMobile ? 268 : isOpen ? 240 : 0;

  return (
    <>
      {isMobile && isOpen && (
        <div
          onClick={onClose}
          aria-hidden="true"
          style={{
            position: "fixed",
            inset: 0,
            top: 56,
            background: "rgba(0,0,0,0.55)",
            zIndex: 88,
          }}
        />
      )}
      <nav
        aria-label="Primary"
        aria-hidden={!isOpen ? "true" : undefined}
        // A closed drawer/rail leaves the tab order and is hidden from assistive
        // tech, so its links are not focusable while the navigation is shut.
        {...(!isOpen ? { inert: "" } : {})}
        className={`shell-sidebar${isOpen ? " shell-open" : ""}`}
        style={{
          position: "fixed",
          top: 56,
          left: 0,
          bottom: 0,
          width,
          background: C.baseElevated,
          borderRight: isOpen ? `1px solid ${C.border}` : "none",
          overflowX: "hidden",
          overflowY: "auto",
          transition: "width 0.18s ease",
          zIndex: 90,
          paddingBottom: isMobile ? 78 : 12,
          visibility: isOpen ? "visible" : "hidden",
        }}
      >
        <div style={{ minWidth: isMobile ? 268 : 240, padding: "10px 0 4px" }}>
          {NAV_SECTIONS.map((section) => (
            <div key={section.label} style={{ marginBottom: 6 }}>
              <div
                style={{
                  fontSize: 9.5,
                  fontWeight: 800,
                  letterSpacing: 1.4,
                  textTransform: "uppercase",
                  color: C.faint,
                  padding: "12px 18px 5px",
                }}
              >
                {section.label}
              </div>
              {section.items.map((item) => {
                const active = activeKey === item.key;
                return (
                  <a
                    key={item.key}
                    href={item.href}
                    aria-current={active ? "page" : undefined}
                    onClick={isMobile ? onClose : undefined}
                    style={{
                      display: "flex",
                      alignItems: "center",
                      gap: 11,
                      padding: "9px 18px",
                      fontSize: 13,
                      fontWeight: active ? 600 : 400,
                      color: active ? C.text : C.muted,
                      textDecoration: "none",
                      background: active ? C.strategyDim : "transparent",
                      borderLeft: `2px solid ${active ? C.gold : "transparent"}`,
                      transition: "background 0.14s, color 0.14s",
                    }}
                  >
                    <Icon name={item.icon} size={17} color={active ? C.gold : C.faint} />
                    <span>{item.label}</span>
                  </a>
                );
              })}
            </div>
          ))}
        </div>
      </nav>
    </>
  );
}

/* ---------- Mobile bottom navigation ---------- */

function MobileBottomNav({ activeKey }) {
  return (
    <nav
      aria-label="Primary mobile"
      style={{
        position: "fixed",
        bottom: 0,
        left: 0,
        right: 0,
        height: 62,
        background: C.baseElevated,
        borderTop: `1px solid ${C.border}`,
        display: "flex",
        alignItems: "stretch",
        zIndex: 95,
        paddingBottom: "env(safe-area-inset-bottom, 0px)",
      }}
    >
      {MOBILE_NAV.map((item) => {
        const active = activeKey === item.key;
        return (
          <a
            key={item.key}
            href={item.href}
            aria-current={active ? "page" : undefined}
            style={{
              flex: 1,
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              justifyContent: "center",
              gap: 3,
              textDecoration: "none",
              color: active ? C.gold : C.faint,
              fontSize: 10,
              fontWeight: active ? 700 : 500,
              letterSpacing: 0.3,
              paddingTop: 6,
            }}
          >
            <Icon name={item.icon} size={19} color={active ? C.gold : C.faint} />
            <span>{item.label}</span>
          </a>
        );
      })}
    </nav>
  );
}

/* ---------- Shell ---------- */

export default function Shell({ children, executionMode = "PAPER" }) {
  const pathname = usePathname();
  const isMobile = useIsMobile(900);
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [authUser, setAuthUser] = useState(null);

  // Lightweight auth check — reads session from localStorage and checks status
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const { getSessionId } = await import("@/lib/session");
        const { getStatus, getMe } = await import("@/lib/api");
        const session = getSessionId();
        if (!session) return;
        const status = await getStatus();
        if (status.logged_in) {
          const me = await getMe();
          if (!cancelled) setAuthUser(me);
        }
      } catch {
        // Not logged in or session expired — silently ignore
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const handleLogout = useCallback(async () => {
    try {
      const { logoutUser } = await import("@/lib/api");
      const { clearSessionId } = await import("@/lib/session");
      await logoutUser();
      clearSessionId();
    } catch {
      // Ignore
    }
    setAuthUser(null);
  }, []);

  const activeKey = useMemo(() => getActiveKey(pathname), [pathname]);

  // Drawer defaults: open on desktop, closed on mobile.
  useEffect(() => {
    setSidebarOpen(!isMobile);
  }, [isMobile]);

  // Close drawer after navigating on mobile.
  useEffect(() => {
    if (isMobile) setSidebarOpen(false);
  }, [pathname, isMobile]);

  const contentMarginLeft = isMobile || !sidebarOpen ? 0 : 240;
  const bottomPad = isMobile ? 78 : 24;
  const topPad = 56 + (isMobile ? 16 : 24);

  return (
    <MarketStatusProvider>
      <style>{`
        @keyframes sn-spin { to { transform: rotate(360deg); } }
        @media (prefers-reduced-motion: reduce) {
          *, *::before, *::after {
            animation-duration: 0.001ms !important;
            animation-iteration-count: 1 !important;
            transition-duration: 0.001ms !important;
          }
        }
        a:focus-visible, button:focus-visible, select:focus-visible,
        input:focus-visible, [tabindex]:focus-visible {
          outline: 2px solid ${C.gold};
          outline-offset: 2px;
          border-radius: 4px;
        }
        .skip-to-content:focus {
          left: 12px !important;
        }
        ::selection { background: ${C.strategyGlow}; color: ${C.text}; }
        table { font-variant-numeric: tabular-nums; }
      `}</style>

      <a
        href="#main-content"
        className="skip-to-content"
        style={{
          position: "absolute",
          left: -9999,
          top: 8,
          zIndex: 300,
          background: C.gold,
          color: "#0B0E14",
          padding: "8px 14px",
          borderRadius: 8,
          fontSize: 12,
          fontWeight: 700,
        }}
      >
        Skip to content
      </a>

      <TopBar
        executionMode={executionMode}
        sidebarOpen={sidebarOpen}
        onToggleSidebar={() => setSidebarOpen((v) => !v)}
        authUser={authUser}
        onLogout={handleLogout}
        isMobile={isMobile}
      />

      <Sidebar
        activeKey={activeKey}
        isMobile={isMobile}
        isOpen={sidebarOpen}
        onClose={() => setSidebarOpen(false)}
      />

      {isMobile && <MobileBottomNav activeKey={activeKey} />}

      <main
        id="main-content"
        style={{
          background: C.base,
          minHeight: "100vh",
          paddingTop: topPad,
          paddingLeft: contentMarginLeft,
          paddingBottom: bottomPad,
          transition: "padding-left 0.18s ease",
        }}
      >
        <div
          style={{
            padding: isMobile ? "0 12px" : "0 24px",
            maxWidth: 1680,
            margin: "0 auto",
          }}
        >
          {children}
        </div>
      </main>
    </MarketStatusProvider>
  );
}
