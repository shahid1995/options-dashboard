// Shared resolver for the public sender origin used as Google's redirect_uri.
//
// The Google OAuth sender must be the authorized PUBLIC sender (a Vercel
// preview/production origin), never the authenticated receiver preview.
// This helper is the single source of truth for both login entry points
// (homepage AuthModal and the dedicated /login page).
//
// Configuration aliases (first non-empty wins):
//   NEXT_PUBLIC_PUBLIC_APP_URL, NEXT_PUBLIC_SENDER_URL, NEXT_PUBLIC_PUBLIC_URL
//
// Validation policy:
//   - Remote origins must use HTTPS.
//   - localhost / 127.0.0.1 may use HTTP for intentional local development.
//   - Credentials / userinfo are rejected.
//   - Paths, query strings, and fragments are rejected.
//   - Default ports are normalized away by the URL parser (443 for https,
//     80 for http). Non-default ports are preserved as part of the origin.
//   - Missing or invalid configuration returns null (fail safe).
//   - Never falls back to window.location.origin.
//
// The function accepts an optional override:
//   - resolvePublicSenderOrigin() reads the documented environment aliases.
//   - resolvePublicSenderOrigin(rawUrl) validates the provided string.
//   - resolvePublicSenderOrigin({ url }) validates the provided url field.

function _normalizeInput(raw) {
  if (raw === null || raw === undefined) return null;
  if (typeof raw === "string") return raw;
  if (typeof raw === "object") {
    if (typeof raw.url === "string") return raw.url;
    if (typeof raw.raw === "string") return raw.raw;
    if (typeof raw.origin === "string") return raw.origin;
    if (typeof raw.value === "string") return raw.value;
  }
  return null;
}

export function resolvePublicSenderOrigin(raw) {
  const input = raw === undefined ? null : raw;
  let source;
  if (input === null) {
    source =
      (typeof process !== "undefined" && process.env
        ? process.env.NEXT_PUBLIC_PUBLIC_APP_URL ||
          process.env.NEXT_PUBLIC_SENDER_URL ||
          process.env.NEXT_PUBLIC_PUBLIC_URL ||
          ""
        : "") || "";
  } else {
    const normalized = _normalizeInput(input);
    if (normalized === null) return null;
    source = normalized;
  }

  if (typeof source !== "string" || source.trim() === "") return null;
  let url;
  try {
    url = new URL(source.trim());
  } catch {
    return null;
  }

  const isLocal = url.hostname === "localhost" || url.hostname === "127.0.0.1";

  // Protocol policy: HTTPS required for remote; HTTP allowed only for localhost.
  if (url.protocol === "https:") {
    // ok
  } else if (isLocal && url.protocol === "http:") {
    // ok
  } else {
    return null;
  }

  // Reject credentials / userinfo.
  if (url.username !== "" || url.password !== "") return null;

  // Reject paths, query strings, and fragments.
  if (url.pathname !== "/" && url.pathname !== "") return null;
  if (url.search !== "") return null;
  if (url.hash !== "") return null;

  // Port policy: URL.origin normalizes default ports (443/80) and preserves
  // non-default ports. No additional restriction beyond the protocol policy.
  return url.origin;
}

// Aliases for compatibility with callers and tests.
export const resolveSenderOrigin = resolvePublicSenderOrigin;
export const getPublicSenderOrigin = resolvePublicSenderOrigin;
export const validatePublicSenderOrigin = resolvePublicSenderOrigin;
export const resolvePublicOrigin = resolvePublicSenderOrigin;

const defaultExport = resolvePublicSenderOrigin;
export default defaultExport;
