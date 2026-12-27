import axios from "axios";

export const api = axios.create({
  baseURL: process.env.NEXT_PUBLIC_API_URL,
  withCredentials: true,
});

// ---- F-09: CSRF synchronizer token (in-memory only) ------------------------
// The backend requires X-CSRF-Token on cookie-authenticated unsafe requests.
// The token is bound to the current session and returned by login/verify
// responses and GET /auth/csrf. It is kept in memory only (never localStorage)
// and cleared on logout.
let csrfToken = null;
let csrfRequest = null;

export const getCsrfToken = () => csrfToken;

export const setCsrfToken = (token) => {
  csrfToken = typeof token === "string" && token ? token : null;
};

export const clearCsrfToken = () => {
  csrfToken = null;
  csrfRequest = null;
};

const CSRF_UNSAFE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
// Mirrors the backend's pre-auth exempt paths in app/main.py.
const CSRF_EXEMPT_PATHS = new Set([
  "/auth/login",
  "/auth/callback",
  "/auth/register",
  "/auth/verify-email",
  "/auth/resend-verification",
  "/auth/claim/request",
  "/auth/claim/complete",
  "/auth/login-email",
  "/auth/google",
  "/auth/google/state",
  "/auth/forgot-password",
  "/auth/reset-password",
  "/auth/mfa/verify",
]);

const requestPath = (config) => {
  const url = config?.url || "";
  try {
    const base = config?.baseURL || api.defaults.baseURL || "http://localhost";
    return new URL(url, base).pathname;
  } catch {
    return url.split("?")[0];
  }
};

const fetchCsrfToken = async () => {
  if (!csrfRequest) {
    csrfRequest = api
      .get("/auth/csrf")
      .then((r) => {
        if (r.data?.csrf_token) setCsrfToken(r.data.csrf_token);
        return csrfToken;
      })
      .finally(() => {
        csrfRequest = null;
      });
  }
  return csrfRequest;
};

api.interceptors.request.use(async (config) => {
  const method = (config.method || "get").toUpperCase();
  if (!CSRF_UNSAFE_METHODS.has(method)) return config;
  if (CSRF_EXEMPT_PATHS.has(requestPath(config))) return config;

  if (!csrfToken) {
    try {
      await fetchCsrfToken();
    } catch {
      // No active session (or server unreachable): let the actual request
      // return the authoritative auth/network error.
    }
  }
  if (csrfToken) {
    config.headers["X-CSRF-Token"] = csrfToken;
  }
  return config;
});

// Surface the backend's error detail (or a clear network message) instead of
// axios's generic "Request failed with status code NNN".
api.interceptors.response.use(
  (response) => {
    const token = response?.data?.csrf_token;
    if (typeof token === "string" && token) setCsrfToken(token);
    return response;
  },
  (error) => {
    const detail = error.response?.data?.detail;
    if (
      error.response?.status === 403 &&
      typeof detail === "string" &&
      detail.toLowerCase().includes("csrf") &&
      error.config &&
      !error.config._csrfRetried
    ) {
      // Session-bound token rotated (e.g., server key change): refresh once.
      error.config._csrfRetried = true;
      csrfToken = null;
      return api(error.config);
    }
    if (typeof detail === "string" && detail) {
      error.message = detail;
    } else if (!error.response) {
      error.message = "Could not reach the server. Check your connection and try again.";
    }
    return Promise.reject(error);
  }
);

export const loginUrl = () => `${process.env.NEXT_PUBLIC_API_URL}/auth/login`;

export const isAuthError = (e) => e?.response?.status === 401;

export const getStatus = () => api.get("/auth/status").then((r) => r.data);

// ---- Phase 10.2B-5: email/password auth (manual verification) ----

export const registerEmail = (email, password, displayName) =>
  api
    .post("/auth/register", { email, password, display_name: displayName })
    .then((r) => r.data);

export const loginEmail = (email, password) =>
  api.post("/auth/login-email", { email, password }).then((r) => r.data);

// F-01: email verification, resend, and legacy account owner-claim flows.
export const verifyEmail = (token) =>
  api.post("/auth/verify-email", { token }).then((r) => r.data);

export const resendVerification = (email) =>
  api.post("/auth/resend-verification", { email }).then((r) => r.data);

export const requestClaim = (email) =>
  api.post("/auth/claim/request", { email }).then((r) => r.data);

export const completeClaim = (token, newPassword) =>
  api
    .post("/auth/claim/complete", { token, new_password: newPassword })
    .then((r) => r.data);

export const getMe = () => api.get("/auth/me").then((r) => r.data);

export const logoutUser = () =>
  api.post("/auth/logout").then((r) => {
    clearCsrfToken();
    return r.data;
  });

// ---- F-06: password recovery / change ----
export const forgotPassword = (email) =>
  api.post("/auth/forgot-password", { email }).then((r) => r.data);

export const resetPassword = (token, newPassword) =>
  api.post("/auth/reset-password", { token, new_password: newPassword }).then((r) => r.data);

export const changePassword = (currentPassword, newPassword) =>
  api
    .post("/auth/change-password", {
      current_password: currentPassword,
      new_password: newPassword,
    })
    .then((r) => r.data);

export const getCsrf = () => api.get("/auth/csrf").then((r) => r.data);

// ---- Priority D: step-up re-authentication ----
// A step-up proof is short-lived (<= 5 minutes), single-use and bound to the
// current user, session and purpose. It is returned only in a JSON response
// and sent back via the X-Step-Up-Token header — never placed in a URL,
// persisted in storage, or logged.
const withStepUpConfig = (stepUpToken, config = {}) =>
  stepUpToken
    ? {
        ...config,
        headers: { ...(config.headers || {}), "X-Step-Up-Token": stepUpToken },
      }
    : config;

export const stepUp = (purpose, { password, code, recoveryCode } = {}) =>
  api
    .post("/auth/step-up", {
      purpose,
      ...(password !== undefined ? { password } : {}),
      ...(code ? { code } : {}),
      ...(recoveryCode ? { recovery_code: recoveryCode } : {}),
    })
    .then((r) => r.data);

// ---- F-07: TOTP MFA + single-use recovery codes (step-up protected) ----
export const getMfaStatus = () => api.get("/auth/mfa/status").then((r) => r.data);

export const enrollMfa = (stepUpToken) =>
  api
    .post("/auth/mfa/enroll", null, withStepUpConfig(stepUpToken))
    .then((r) => r.data);

export const enableMfa = (code, stepUpToken) =>
  api
    .post("/auth/mfa/enable", { code }, withStepUpConfig(stepUpToken))
    .then((r) => r.data);

export const disableMfa = ({ password, code, recoveryCode } = {}, stepUpToken) =>
  api
    .post(
      "/auth/mfa/disable",
      {
        password,
        code,
        ...(recoveryCode ? { recovery_code: recoveryCode } : {}),
      },
      withStepUpConfig(stepUpToken)
    )
    .then((r) => r.data);

export const regenerateRecoveryCodes = (stepUpToken) =>
  api
    .post(
      "/auth/mfa/recovery-codes/regenerate",
      null,
      withStepUpConfig(stepUpToken)
    )
    .then((r) => r.data);

// Completes an MFA-gated login. The challenge token is single-use.
export const verifyMfa = (challengeToken, { code, recoveryCode } = {}) =>
  api
    .post("/auth/mfa/verify", {
      challenge_token: challengeToken,
      ...(recoveryCode ? { recovery_code: recoveryCode } : { code }),
    })
    .then((r) => r.data);

// ---- F-12: session inventory ----
export const getSessions = () => api.get("/auth/sessions").then((r) => r.data);

export const revokeSession = (id) => api.delete(`/auth/sessions/${id}`).then((r) => r.data);

export const logoutAll = () =>
  api.post("/auth/logout-all").then((r) => {
    clearCsrfToken();
    return r.data;
  });

// ---- Phase A: Google OAuth ----

// Phase A security: Generate HMAC-signed state for nonce binding.
// The frontend calls this before redirecting to Google, then includes
// the returned state in the Google OAuth URL.  On callback, the state
// is sent alongside the id_token so the backend can validate the nonce.
export const getGoogleState = () =>
  api.post("/auth/google/state").then((r) => r.data);

// Phase A security: state parameter binds the nonce to the auth attempt.
export const loginGoogle = (credential, state) =>
  api.post("/auth/google", { credential, state }).then((r) => r.data);

// F-01: authenticated linking of a verified Google identity to the signed-in
// account.  Requires the current HttpOnly cookie session (and CSRF token) and
// a fresh backend state/nonce bound to the browser.
export const linkGoogle = (credential, state) =>
  api.post("/auth/google/link", { credential, state }).then((r) => r.data);

// ---- Analytics Token (Phase 10.2B-4 frontend integration) ----

export const connectBroker = (
  broker,
  apiKey,
  apiSecret,
  redirectUri,
  displayLabel,
  stepUpToken
) =>
  api
    .post(
      "/auth/connect",
      {
        broker,
        api_key: apiKey,
        api_secret: apiSecret,
        redirect_uri: redirectUri,
        display_label: displayLabel,
      },
      withStepUpConfig(stepUpToken)
    )
    .then((r) => r.data);

// Authenticated BYO broker OAuth start: uses the user's own stored API
// credentials and a user/session-bound state. Returns authorization_url.
export const startBrokerConnect = (broker = "UPSTOX", returnPath, stepUpToken) =>
  api
    .post(
      "/auth/broker/connect/start",
      {
        broker,
        ...(returnPath ? { return_path: returnPath } : {}),
      },
      withStepUpConfig(stepUpToken)
    )
    .then((r) => r.data);

export const connectAnalyticsToken = (
  analyticsToken,
  broker = "UPSTOX",
  stepUpToken
) =>
  api
    .post(
      "/auth/connect-analytics-token",
      { broker, analytics_token: analyticsToken },
      withStepUpConfig(stepUpToken)
    )
    .then((r) => r.data);

export const getAnalyticsTokenStatus = (broker = "UPSTOX") =>
  api.get("/auth/analytics-token/status", { params: { broker } }).then((r) => r.data);

export const removeAnalyticsToken = (broker = "UPSTOX", stepUpToken) =>
  api
    .delete("/auth/analytics-token", withStepUpConfig(stepUpToken, { params: { broker } }))
    .then((r) => r.data);

export const getExpiries = (symbol) =>
  api.get(`/chains/${symbol}/expiries`).then((r) => r.data);

export const getChain = (symbol, expiryDate) =>
  api
    .get(`/chains/${symbol}`, { params: { expiry_date: expiryDate } })
    .then((r) => r.data);

// ---- Paper trading journal (DB-backed, trades + legs tables) ----

export const submitPaperFill = (order) => api.post("/paper/fills", order).then((r) => r.data);

export const closePaperLeg = (tradeId, legId, exitPrice) =>
  api.post(`/paper/trades/${tradeId}/legs/${legId}/close`, { exit_price: exitPrice }).then((r) => r.data);

export const getPaperJournal = () => api.get("/paper/journal").then((r) => r.data);

export const getMarketStatus = () =>
  api.get("/paper/market-status").then((r) => ({ ...r.data, tradeDate: r.data.trade_date }));

// ---- Phase 5.0: server-authoritative paper trading ----
// The backend decides fills, positions, cash, realized P&L and order status;
// these endpoints expose that state. The frontend only displays it.

export const submitPaperExecution = (payload) =>
  api.post("/paper/executions", payload).then((r) => r.data);

export const exitPaperPosition = (positionId, payload) =>
  api.post(`/paper/positions/${positionId}/exit`, payload).then((r) => r.data);

// ---- Phase 5.2: bulk paper position exit ----
// Server-authoritative bulk operations: EXIT STRATEGY (one strategy
// execution) and EXIT ALL (every open position). The backend owns the bulk
// operation, validates everything up front, and is idempotent per key.

export const exitPaperStrategy = (executionId, payload) =>
  api.post(`/paper/executions/${executionId}/exit-all`, payload).then((r) => r.data);

export const exitAllPaperPositions = (payload) =>
  api.post("/paper/positions/exit-all", payload).then((r) => r.data);

export const getPaperPositions = () => api.get("/paper/positions").then((r) => r.data);

export const getPaperPositionsFiltered = (params = {}) =>
  api.get("/paper/positions", { params }).then((r) => r.data);

// ---- Phase 6.6.3: canonical orders endpoint with server-side filtering ----
// Backward-compatible: no params returns all orders.
// New params: status, symbol, action, option_type, kind,
//             strategy_execution_id, limit, offset.

export const getPaperOrders = () => api.get("/paper/orders").then((r) => r.data);

export const getPaperOrdersFiltered = (params = {}) =>
  api.get("/paper/orders", { params }).then((r) => r.data);

export const getPaperPortfolio = () => api.get("/paper/portfolio").then((r) => r.data);

export const getPaperReconcile = () => api.get("/paper/reconcile").then((r) => r.data);

export const resetPaperPortfolio = () =>
  api.post("/paper/portfolio/reset").then((r) => r.data);

// ---- Phase 6.6.5: Exit preview + confirmation ----

export const previewExitIntent = (payload) =>
  api.post("/paper/exit-intent/preview", payload).then((r) => r.data);

export const confirmExitIntent = (payload) =>
  api.post("/paper/exit-intent", payload).then((r) => r.data);

// ---- Phase 6.6.6: live position valuation ----

export const getPositionsValuation = () =>
  api.get("/paper/positions/valuation").then((r) => r.data);

// ---- Phase 5.1: portfolio & journal analytics ----
// ONE authoritative analytics response (summary + performance + equity curve
// + drawdown + strategy performance + positions + journal).

export const getPaperAnalytics = (params) =>
  api.get("/paper/analytics", { params }).then((r) => r.data);

// ---- Phase 7.0: trade annotations (tags & notes) ----
export const updateTradeAnnotations = (executionId, data) =>
  api.put(`/paper/analytics/trades/${executionId}/annotations`, data).then((r) => r.data);

// ---- Phase 7.1: trade detail + strategy detail drill-down ----
export const getTradeDetail = (executionId) =>
  api.get(`/paper/analytics/trades/${executionId}`).then((r) => r.data);
export const getStrategyDetail = (strategyName) =>
  api.get(`/paper/analytics/strategies/${encodeURIComponent(strategyName)}`).then((r) => r.data);

// ---- Phase 6.0: capital & margin foundation ----
// Server-authoritative capital summary: premium outlay, broker margin,
// estimated capital, paper capital — each with source/status. Read-only.

export const getPaperCapital = () => api.get("/paper/capital").then((r) => r.data);

// ---- Phase 6.4.1: broker profile & connection diagnostics ----
// Read-only: verifies the authenticated Upstox connection and returns the
// NORMALIZED safe profile (never credentials). The backend serves a short
// user-scoped cache; pass refresh=true to bypass it (manual refresh). This
// is NOT polled — profile is not tick data.

export const getBrokerProfile = (refresh = false) =>
  api
    .get("/paper/broker/profile", { params: refresh ? { refresh: true } : {} })
    .then((r) => r.data);

export const chainWsUrl = (symbol, expiryDate) => {
  const base = process.env.NEXT_PUBLIC_API_URL || "";
  const wsBase = base.replace(/^http/, "ws");
  return `${wsBase}/chains/ws/${symbol}?expiry_date=${encodeURIComponent(expiryDate)}`;
};

// WebSocket authentication is cookie-only: the browser sends the HttpOnly
// session cookie on the WS handshake, so no session identifier is placed in
// the subprotocol list (subprotocol values can leak into logs/history).
export const chainWsProtocols = () => undefined;

// ---- Phase 6.7: strategy templates (CRUD) ----

export const getStrategyTemplates = () =>
  api.get("/paper/templates").then((r) => r.data);

export const createStrategyTemplate = (payload) =>
  api.post("/paper/templates", payload).then((r) => r.data);

export const getStrategyTemplate = (id) =>
  api.get(`/paper/templates/${id}`).then((r) => r.data);

export const updateStrategyTemplate = (id, payload) =>
  api.put(`/paper/templates/${id}`, payload).then((r) => r.data);

export const duplicateStrategyTemplate = (id, newName) =>
  api
    .post(`/paper/templates/${id}/duplicate`, null, { params: newName ? { new_name: newName } : {} })
    .then((r) => r.data);

export const deleteStrategyTemplate = (id) =>
  api.delete(`/paper/templates/${id}`).then((r) => r.data);

// ---- Phase 6.8C/6.8D: strategy resolution API ----

export const resolveInlineLegs = (payload) =>
  api.post("/paper/resolve", payload).then((r) => r.data);

export const resolveTemplateLegs = (templateId) =>
  api.post(`/paper/templates/${templateId}/resolve`).then((r) => r.data);

// ---- Phase 6.9: dynamic template execution bridge ----

export const executeTemplatePreview = (templateId) =>
  api.post(`/paper/templates/${templateId}/execute/preview`).then((r) => r.data);

export const executeTemplate = (templateId, payload) =>
  api.post(`/paper/templates/${templateId}/execute`, payload).then((r) => r.data);

// ---- Phase 8D: GEX Intelligence APIs ----

export const getGexHistory = (params = {}) =>
  api.get("/gex/history", { params }).then((r) => r.data);

export const getGexRegime = (params = {}) =>
  api.get("/gex/regime", { params }).then((r) => r.data);

export const getGexFlip = (params = {}) =>
  api.get("/gex/flip", { params }).then((r) => r.data);

export const getGexWalls = (params = {}) =>
  api.get("/gex/walls", { params }).then((r) => r.data);

export const getGexAnalytics = (params = {}) =>
  api.get("/gex/analytics", { params }).then((r) => r.data);

export const getGexStats = (params = {}) =>
  api.get("/gex/stats", { params }).then((r) => r.data);

export const getGexDataQuality = () =>
  api.get("/gex/data-quality").then((r) => r.data);

export const getGexLive = (symbol, expiryDate) =>
  api.get("/gex/live", { params: { symbol, expiry_date: expiryDate } }).then((r) => r.data);

// Captured GEX snapshots (discrete, owner-scoped captures — NOT reconstructed
// historical GEX).  GET /gex/snapshots is authenticated and returns only the
// current user's snapshots.
export const getGexSnapshots = (symbol, params = {}) =>
  api.get("/gex/snapshots", { params: { symbol, ...params } }).then((r) => r.data);

export const getGexSnapshotsCount = (symbol) =>
  api
    .get("/gex/snapshots/count", { params: symbol ? { symbol } : {} })
    .then((r) => r.data);

