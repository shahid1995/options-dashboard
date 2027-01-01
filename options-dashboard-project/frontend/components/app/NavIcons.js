"use client";
/**
 * Inline Lucide-style navigation icons.
 *
 * Small, dependency-free SVG set for the authenticated app shell and page
 * headers. Stroke-based (1.75), 24x24 viewBox, currentColor so every icon
 * inherits the active/emphasis color token. No emoji as navigation icons.
 */

const ICONS = {
  home: "M3 10.5 12 3l9 7.5M5.25 9.75V20.25h13.5V9.75M9.75 20.25v-6h4.5v6",
  market: "M3 3v18h18M7.5 15l3.75-4.5 3 3L20.25 8.25",
  gex: "M4 19V5m0 14h16M8.25 15.75v-6m3.75 6V6.75m3.75 9v-3.75",
  lab: "M9 3v6.75L4.5 18.75A2.25 2.25 0 0 0 6.5 21h11a2.25 2.25 0 0 0 2-3.25L15 9.75V3M8.25 3h7.5M6.75 15.75h10.5",
  strategies: "M4.5 6.75A2.25 2.25 0 0 1 6.75 4.5h10.5a2.25 2.25 0 0 1 2.25 2.25v10.5a2.25 2.25 0 0 1-2.25 2.25H6.75a2.25 2.25 0 0 1-2.25-2.25V6.75ZM8.25 9.75h7.5m-7.5 4.5h4.5",
  desk: "M3.75 7.5h16.5A1.5 1.5 0 0 1 21.75 9v8.25a1.5 1.5 0 0 1-1.5 1.5H3.75a1.5 1.5 0 0 1-1.5-1.5V9a1.5 1.5 0 0 1 1.5-1.5Zm4.5 12v2.25m7.5-2.25v2.25M2.25 12.75h19.5",
  performance: "M3.75 19.5h16.5M6.75 16.5v-4.5m5.25 4.5V6.75m5.25 9.75v-7.5",
  connections: "M9 7.5H6.75a4.5 4.5 0 0 0 0 9H9m6-9h2.25a4.5 4.5 0 0 1 0 9H15M8.25 12h7.5",
  settings: "M12 15.75a3.75 3.75 0 1 0 0-7.5 3.75 3.75 0 0 0 0 7.5Zm7.5-3.75c0 .53-.06 1.05-.17 1.55l1.86 1.45-1.5 2.6-2.2-.88a7.4 7.4 0 0 1-2.68 1.55l-.33 2.35h-3l-.33-2.35a7.4 7.4 0 0 1-2.68-1.55l-2.2.88-1.5-2.6 1.86-1.45a7.7 7.7 0 0 1 0-3.1L4.77 9.25l1.5-2.6 2.2.88a7.4 7.4 0 0 1 2.68-1.55l.33-2.35h3l.33 2.35a7.4 7.4 0 0 1 2.68 1.55l2.2-.88 1.5 2.6-1.86 1.45c.11.5.17 1.02.17 1.55Z",
  menu: "M4.5 7.5h15m-15 4.5h15m-15 4.5h15",
  close: "M6.75 6.75l10.5 10.5M17.25 6.75 6.75 17.25",
  chevronDown: "M6.75 9.75 12 15l5.25-5.25",
  chevronRight: "M9.75 6.75 15 12l-5.25 5.25",
  bell: "M6.75 10.5a5.25 5.25 0 0 1 10.5 0c0 4.5 1.5 5.25 1.5 5.25H5.25s1.5-.75 1.5-5.25Zm3 8.25a2.25 2.25 0 0 0 4.5 0",
  user: "M12 12.75a3.75 3.75 0 1 0 0-7.5 3.75 3.75 0 0 0 0 7.5Zm-7.5 7.5a7.5 7.5 0 0 1 15 0",
  search: "M10.5 16.5a6 6 0 1 0 0-12 6 6 0 0 0 0 12Zm4.5-1.5 5.25 5.25",
  logout: "M9.75 19.5H5.25A1.5 1.5 0 0 1 3.75 18V6a1.5 1.5 0 0 1 1.5-1.5h4.5m6 12 4.5-4.5m0 0-4.5-4.5m4.5 4.5h-11.25",
  alert: "M12 8.25v5.25m0 3.75h.01M10.3 4.5 3.4 16.5a2 2 0 0 0 1.73 3h13.74a2 2 0 0 0 1.73-3L13.7 4.5a2 2 0 0 0-3.4 0Z",
  check: "M5.25 12.75 9.75 17.25l9-9.75",
  refresh: "M20.25 12a8.25 8.25 0 1 1-2.4-5.82M20.25 4.5v4.5h-4.5",
  plus: "M12 5.25v13.5M5.25 12h13.5",
  star: "M12 4.5l2.4 4.95 5.35.75-3.87 3.83.92 5.47L12 17.05 7.2 19.5l.92-5.47L4.25 10.2l5.35-.75L12 4.5Z",
};

export const ICON_NAMES = Object.keys(ICONS);

export default function Icon({ name, size = 18, strokeWidth = 1.75, color = "currentColor", style, ...rest }) {
  const path = ICONS[name];
  if (!path) return null;
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke={color}
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
      style={{ flexShrink: 0, display: "block", ...style }}
      {...rest}
    >
      <path d={path} />
    </svg>
  );
}
