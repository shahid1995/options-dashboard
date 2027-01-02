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
  const providerStatus = status.status;
  if (providerStatus === "not_connected") {
    return ANALYTICS_TOKEN_STATES.NOT_CONNECTED;
  }
  if (providerStatus === "entitlement") {
    return ANALYTICS_TOKEN_STATES.ENTITLEMENT;
  }
  if (providerStatus === "forbidden") {
    return ANALYTICS_TOKEN_STATES.FORBIDDEN;
  }
  if (providerStatus === "invalid" || status.valid === false) {
    return ANALYTICS_TOKEN_STATES.INVALID;
  }
  if (providerStatus === "unverified" || status.valid === null) {
    return ANALYTICS_TOKEN_STATES.UNVERIFIED;
  }
  // A verified connected state requires an explicit connected status (or a
  // legacy payload with no status field).  Any other/contradictory value must
  // not be treated as usable.
  if (
    providerStatus === undefined ||
    providerStatus === null ||
    providerStatus === "" ||
    providerStatus === "connected"
  ) {
    return ANALYTICS_TOKEN_STATES.CONNECTED;
  }
  return ANALYTICS_TOKEN_STATES.NOT_CONNECTED;
}

export function isAnalyticsTokenUsable(status) {
  return analyticsTokenState(status) === ANALYTICS_TOKEN_STATES.CONNECTED;
}