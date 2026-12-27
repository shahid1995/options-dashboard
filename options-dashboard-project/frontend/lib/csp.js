// Content-Security-Policy builder used by middleware.js (production nonce).
// Kept dependency-free so it can be unit-tested outside the Next.js runtime.

export const DEFAULT_API_URL =
  "https://options-dashboard-production-fb47.up.railway.app";

const GOOGLE_ORIGINS = "https://accounts.google.com";

export function buildCsp({
  nonce = "",
  apiUrl,
  isDev = false,
} = {}) {
  let apiOrigin = "";
  let apiWsOrigin = "";
  try {
    const parsed = new URL(apiUrl || DEFAULT_API_URL);
    apiOrigin = parsed.origin;
    apiWsOrigin = `${parsed.protocol === "https:" ? "wss:" : "ws:"}//${parsed.host}`;
  } catch {
    apiOrigin = "";
    apiWsOrigin = "";
  }

  // Production: no 'unsafe-inline' and no 'unsafe-eval'; Next.js inlines its
  // own bootstrap scripts with the per-request nonce. Dev additionally needs
  // 'unsafe-eval' for React refresh / webpack HMR.
  const scriptSrc = [
    "'self'",
    nonce ? `'nonce-${nonce}'` : "",
    isDev ? "'unsafe-eval'" : "",
    GOOGLE_ORIGINS,
  ]
    .filter(Boolean)
    .join(" ");

  const connectSrc = ["'self'", apiOrigin, apiWsOrigin, GOOGLE_ORIGINS]
    .filter(Boolean)
    .join(" ");

  const directives = [
    "default-src 'self'",
    `script-src ${scriptSrc}`,
    // Inline style attributes (React style props) remain in use, so inline
    // styles are still allowed; scripts never rely on inline handlers.
    "style-src 'self' 'unsafe-inline'",
    "script-src-attr 'none'",
    "img-src 'self' data: blob: https:",
    "font-src 'self' data:",
    `connect-src ${connectSrc}`,
    `frame-src ${GOOGLE_ORIGINS}`,
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "object-src 'none'",
  ];
  return directives.join("; ");
}
