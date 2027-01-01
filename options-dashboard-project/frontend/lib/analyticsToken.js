/**
 * Derive the market-data access state from GET /auth/analytics-token/status.
 *
 * Backward compatible with older status payloads that only returned
 * `has_analytics_token`: those are treated as connected.  Newer payloads add
 * `status` (connected | invalid | entitlement | forbidden | unverified | not_connected)
 * and `valid`.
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
  if (status.status === "entitlement") {
    return ANALYTICS_TOKEN_STATES.ENTITLEMENT;
  }
  if (status.status === "forbidden") {
    return ANALYTICS_TOKEN_STATES.FORBIDDEN;
  }
  if (status.status === "invalid" || status.valid === false) {
    return ANALYTICS_TOKEN_STATES.INVALID;
  }
  if (status.status === "unverified" || status.valid === null) {
    return ANALYTICS_TOKEN_STATES.UNVERIFIED;
  }
  return ANALYTICS_TOKEN_STATES.CONNECTED;
}

export function isAnalyticsTokenUsable(status) {
  return analyticsTokenState(status) === ANALYTICS_TOKEN_STATES.CONNECTED;
}
