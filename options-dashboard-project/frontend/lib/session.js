// Browser session transport is cookie-only. The backend sets an HttpOnly,
// Secure session cookie; this module never stores session identifiers in
// localStorage or returns them from the URL.

// Legacy OAuth callback URLs may carry #session_id=.... Scrub it immediately
// so it never lingers in the address bar or history. The value is deliberately
// ignored: the session is established solely by the HttpOnly cookie.
export const captureSessionFromUrl = () => {
  if (typeof window === "undefined") return;
  const hash = window.location.hash;
  if (hash && /(?:^#|&)session_id=/.test(hash)) {
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
  }
};

// ---- F-01: action tokens (verify-email / claim-account / reset-password) ---
// The backend email link carries the raw single-use token in the URL fragment
// (/verify-email#token=..., /claim-account#token=..., or
// /reset-password#token=...). Read it and scrub the URL immediately so the
// token does not linger in the address bar or history.
export const captureActionTokenFromUrl = () => {
  if (typeof window === "undefined") return null;
  const hash = window.location.hash;
  if (!hash || !hash.includes("token=")) return null;

  const params = new URLSearchParams(hash.substring(1));
  const token = params.get("token");
  if (!token) return null;

  const pathname = window.location.pathname;
  const action = pathname.includes("claim-account")
    ? "claim"
    : pathname.includes("reset-password")
      ? "reset"
      : "verify";
  window.history.replaceState(null, "", pathname + window.location.search);
  return { token, action };
};

// ---- F-01: authenticated Google-link intent --------------------------------
// Google OAuth uses a full-page redirect and always returns to the site origin.
// We remember the intended post-callback destination (and whether the attempt
// was a link rather than a login) in sessionStorage so the redirect handler
// calls POST /auth/google/link instead of POST /auth/google.
const GOOGLE_LINK_INTENT_KEY = "options_dashboard_google_link_intent";
const GOOGLE_LINK_RESULT_KEY = "options_dashboard_google_link_result";

export const setGoogleLinkIntent = (redirectPath = "/settings") => {
  try {
    window.sessionStorage.setItem(GOOGLE_LINK_INTENT_KEY, redirectPath);
  } catch (e) {}
};

// Returns the stored redirect path and clears it; null when this redirect is
// a normal sign-in.
export const consumeGoogleLinkIntent = () => {
  try {
    const path = window.sessionStorage.getItem(GOOGLE_LINK_INTENT_KEY);
    if (path) {
      window.sessionStorage.removeItem(GOOGLE_LINK_INTENT_KEY);
      return path;
    }
  } catch (e) {}
  return null;
};

export const setGoogleLinkResult = (result) => {
  try {
    window.sessionStorage.setItem(GOOGLE_LINK_RESULT_KEY, JSON.stringify(result));
  } catch (e) {}
};

export const consumeGoogleLinkResult = () => {
  try {
    const raw = window.sessionStorage.getItem(GOOGLE_LINK_RESULT_KEY);
    if (raw) {
      window.sessionStorage.removeItem(GOOGLE_LINK_RESULT_KEY);
      return JSON.parse(raw);
    }
  } catch (e) {}
  return null;
};

// ---- F-07: pending MFA login challenge -------------------------------------
// When Google sign-in returns an MFA challenge, the single-use challenge
// token is kept in memory only (never persisted to web storage) with a short
// TTL so the auth modal can complete verification. It is removed as soon as
// it is consumed.
const MFA_CHALLENGE_TTL_MS = 10 * 60 * 1000;
export const MFA_REQUIRED_EVENT = "striknova:mfa-required";
let pendingMfaChallenge = null;

export const setPendingMfaChallenge = ({ challengeToken, redirectPath } = {}) => {
  if (!challengeToken) return;
  pendingMfaChallenge = {
    challengeToken,
    redirectPath: redirectPath || "/dashboard",
    expiresAt: Date.now() + MFA_CHALLENGE_TTL_MS,
  };
};

export const consumePendingMfaChallenge = () => {
  const pending = pendingMfaChallenge;
  pendingMfaChallenge = null;
  if (!pending || !pending.challengeToken) return null;
  if (pending.expiresAt && pending.expiresAt < Date.now()) return null;
  return {
    challengeToken: pending.challengeToken,
    redirectPath: pending.redirectPath || "/dashboard",
  };
};

export const clearPendingMfaChallenge = () => {
  pendingMfaChallenge = null;
};

// Only same-origin relative paths may be used as post-login redirect
// destinations. A value like "//evil.com" passes a plain startsWith("/")
// check but is a protocol-relative URL that navigates cross-origin, so it
// must be rejected along with backslash variants. Anything that is not a
// safe in-app path falls back to /dashboard.
export const safeRedirectPath = (value) => {
  if (typeof value !== "string") return "/dashboard";
  if (!value.startsWith("/") || value.startsWith("//") || value.startsWith("/\\")) {
    return "/dashboard";
  }
  return value;
};

// Reads #id_token=... left by Google OAuth redirect flow.
// Returns { idToken, redirectPath, state } and IMMEDIATELY scrubs the URL.
// Security: the JWT is stripped from the address bar before any async work.
export const captureGoogleIdTokenFromUrl = () => {
  if (typeof window === "undefined") return null;
  const hash = window.location.hash;
  if (!hash || !hash.includes("id_token=")) return null;

  // Parse the hash fragment: #state=...&iss=...&id_token=...
  const params = new URLSearchParams(hash.substring(1));
  const idToken = params.get("id_token");
  if (!idToken) return null;

  // Extract redirect path from state parameter when it is a legacy JSON state.
  let redirectPath = "/dashboard";
  try {
    const stateStr = params.get("state");
    if (stateStr) {
      const state = JSON.parse(decodeURIComponent(stateStr));
      if (state.redirect) redirectPath = safeRedirectPath(state.redirect);
    }
  } catch {
    // Ignore non-JSON state — default to /dashboard
  }

  // CRITICAL: strip the token from the URL bar immediately
  window.history.replaceState(null, "", window.location.pathname + window.location.search);

  // Also capture the state parameter (for nonce/browser binding)
  let oauthState = null;
  try {
    const stateStr = params.get("state");
    if (stateStr) oauthState = stateStr;
  } catch {}

  return { idToken, redirectPath, state: oauthState };
};
