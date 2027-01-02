/**
 * Derive the market-data access state from GET /auth/analytics-token/status.
 *
 * Backward compatible with older status payloads that only returned
 * `has_analytics_token`: those are treated as connected.  Newer payloads add
 * `status` (connected | invalid | entitlement | forbidden | unverified | not_connected)
 * and `valid`.
 *
 * A present but unrecognised status never implies a usable token.  When the
 * stored token exists but its status cannot be verified, prefer UNVERIFIED
 * over NOT_CONNECTED so the UI does not imply that no token exists.
 */
export const ANALYTICS_TOKEN_STATES = {
  NOT_CONNECTED: "not_connected",
  CONNECTED: "connected",
  INVALID: "invalid",
  ENTITLEMENT: "entitlement",
  FORBIDDEN: "forbidden",
  UNVERIFIED: "unverified",
};

export function analyticsTokenState(status) {
  if (!status || status.has_analytics_token !== true) {
    return ANALYTICS_TOKEN_STATES.NOT_CONNECTED;
  }
  const providerStatus = status.status;

  // Explicit statuses retain their intended mappings.
  if (providerStatus === "not_connected") {
    return ANALYTICS_TOKEN_STATES.NOT_CONNECTED;
  }
  if (providerStatus === "entitlement") {
    return ANALYTICS_TOKEN_STATES.ENTITLEMENT;
  }
  if (providerStatus === "forbidden") {
    return ANALYTICS_TOKEN_STATES.FORBIDDEN;
  }
  if (providerStatus === "invalid") {
    return ANALYTICS_TOKEN_STATES.INVALID;
  }
  if (providerStatus === "unverified") {
    return ANALYTICS_TOKEN_STATES.UNVERIFIED;
  }

  // Legacy payload: no status field.  A contradictory valid value still
  // overrides the legacy connected default.
  if (providerStatus === undefined) {
    if (status.valid === false) {
      return ANALYTICS_TOKEN_STATES.INVALID;
    }
    if (status.valid === null) {
      return ANALYTICS_TOKEN_STATES.UNVERIFIED;
    }
    return ANALYTICS_TOKEN_STATES.CONNECTED;
  }

  // Explicit connected status is connected unless the valid value contradicts it.
  if (providerStatus === "connected") {
    if (status.valid === false) {
      return ANALYTICS_TOKEN_STATES.INVALID;
    }
    if (status.valid === null) {
      return ANALYTICS_TOKEN_STATES.UNVERIFIED;
    }
    return ANALYTICS_TOKEN_STATES.CONNECTED;
  }

  // Any present but unrecognised status (including null and "") must never be
  // treated as connected or usable.  A contradictory invalid result still
  // surfaces as invalid; otherwise prefer unverified over not_connected.
  if (status.valid === false) {
    return ANALYTICS_TOKEN_STATES.INVALID;
  }
  return ANALYTICS_TOKEN_STATES.UNVERIFIED;
}

export function isAnalyticsTokenUsable(status) {
  return analyticsTokenState(status) === ANALYTICS_TOKEN_STATES.CONNECTED;
}