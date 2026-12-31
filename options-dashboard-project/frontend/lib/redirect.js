export const DEFAULT_NEXT_PATH = "/dashboard";

const MAX_DECODE_DEPTH = 3;
const MAX_PATH_LENGTH = 2048;

function decodeOnce(value) {
  try {
    return decodeURIComponent(value);
  } catch {
    return null;
  }
}

function hasUnsafeShape(value) {
  if (typeof value !== "string" || value.length === 0) return true;
  if (value !== value.trim()) return true;
  if (!value.startsWith("/")) return true;
  if (value.startsWith("//")) return true;
  if (value.includes("\\")) return true;
  // Control characters (including CR, LF, TAB) and DEL.
  if (/[\u0000-\u001f\u007f]/.test(value)) return true;
  // Reject dot segments so paths cannot normalize into another route (for
  // example /./login) or into a protocol-relative form (/..//evil.example).
  const pathOnly = value.split(/[?#]/)[0];
  if (pathOnly.split("/").some((segment) => segment === "." || segment === "..")) return true;
  return false;
}

function isLoginPath(value) {
  const pathOnly = value.split(/[?#]/)[0];
  return pathOnly === "/login" || pathOnly.startsWith("/login/");
}

/**
 * Accepts only same-origin absolute paths that start with a single "/".
 * Rejects external URLs, protocol-relative URLs, backslashes, control
 * characters, leading/trailing whitespace, dot segments, malformed encoding,
 * and encoded variants of those forms. Also rejects the login route itself to
 * prevent redirect loops.
 */
export function isSafeNextPath(raw) {
  if (typeof raw !== "string") return false;
  if (raw.length === 0 || raw.length > MAX_PATH_LENGTH) return false;

  let current = raw;
  for (let depth = 0; depth <= MAX_DECODE_DEPTH; depth += 1) {
    if (hasUnsafeShape(current)) return false;
    if (isLoginPath(current)) return false;
    const decoded = decodeOnce(current);
    // Malformed percent-encoding fails closed instead of reaching navigation.
    if (decoded === null) return false;
    if (decoded === current) break;
    current = decoded;
    if (hasUnsafeShape(current)) return false;
    if (isLoginPath(current)) return false;
  }
  return true;
}

export function sanitizeNextPath(raw, fallback = DEFAULT_NEXT_PATH) {
  return isSafeNextPath(raw) ? raw : fallback;
}

export function buildLoginPath(next, reason) {
  const params = new URLSearchParams();
  params.set("next", sanitizeNextPath(next));
  if (reason) params.set("reason", reason);
  return `/login?${params.toString()}`;
}

export function currentPathFromLocation(pathname, searchParams) {
  const query = searchParams ? searchParams.toString() : "";
  if (!pathname) return DEFAULT_NEXT_PATH;
  return query ? `${pathname}?${query}` : pathname;
}
