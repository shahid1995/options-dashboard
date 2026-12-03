import axios from "axios";
export const api = axios.create({
  baseURL: process.env.NEXT_PUBLIC_API_URL,
  withCredentials: true,
});

// Surface the backend's error detail (or a clear network message) instead of
// axios's generic "Request failed with status code NNN".
api.interceptors.response.use(
  (response) => response,
  (error) => {
    const detail = error.response?.data?.detail;
    if (typeof detail === "string" && detail) {
      error.message = detail;
    } else if (!error.response) {
      error.message = "Could not reach the server. Check your connection and try again.";
    }
    return Promise.reject(error);
  }
);

export const loginUrl = (broker = "UPSTOX") =>
  `${process.env.NEXT_PUBLIC_API_URL}/auth/login?broker=${encodeURIComponent(broker)}`;

// Seamless popup kickoff: mint the single-use, API-origin kick cookie an
// authenticated opener hands to the OAuth popup (the popup's top-level
// popup navigation carries no browser session header. Returns the axios promise;
// the Set-Cookie lands in the browser jar for the API origin.
export const mintPopupKick = (broker) =>
  api.post("/auth/oauth/popup-kick", { broker });

export const isAuthError = (e) => e?.response?.status === 401;

export const getStatus = () => api.get("/auth/status").then((r) => r.data);

// ---- Phase 10.2B-5: email/password auth (manual verification) ----

export const registerEmail = (email, password, displayName) =>
  api
    .post("/auth/register", { email, password, display_name: displayName })
    .then((r) => r.data);

export const loginEmail = (email, password) =>
  api.post("/auth/login-email", { email, password }).then((r) => r.data);

export const getMe = () => api.get("/auth/me").then((r) => r.data);

export const logoutUser = () => api.post("/auth/logout").then((r) => r.data);

// ---- Account security (2026-09-16 plan) — separate from broker OAuth ----

// StrikeNova account login (email/password). Never a broker route: broker
// OAuth initiation stays on loginUrl() → GET /auth/login.
export const loginAccount = (email, password) =>
  api.post("/auth/account/login", { email, password }).then((r) => r.data);

export const logoutAccount = () =>
  api.post("/auth/account/logout").then((r) => r.data);

export const logoutAll = () =>
  api.post("/auth/account/logout-all").then((r) => r.data);

export const getAccountSession = () =>
  api.get("/auth/account/session").then((r) => r.data);

// Registration requires email verification before login — no auto-login.
export const registerAccount = (email, password, displayName) =>
  api
    .post("/auth/account/register", {
      email,
      password,
      display_name: displayName,
    })
    .then((r) => r.data);

export const verifyEmail = (token) =>
  api.post("/auth/account/verify-email", { token }).then((r) => r.data);

export const resendVerification = (email) =>
  api.post("/auth/account/resend-verification", { email }).then((r) => r.data);

// Password recovery + sensitive account changes (2026-09-16 plan Task 4).
// Tokens travel ONLY in transient state / request bodies — never URLs or
// persistent storage.
export const forgotPassword = (email) =>
  api.post("/auth/account/forgot-password", { email }).then((r) => r.data);

export const resetPassword = (token, newPassword) =>
  api
    .post("/auth/account/reset-password", { token, new_password: newPassword })
    .then((r) => r.data);

export const changePassword = (currentPassword, newPassword) =>
  api
    .post("/auth/account/change-password", {
      current_password: currentPassword,
      new_password: newPassword,
    })
    .then((r) => r.data);

export const changeEmail = (newEmail) =>
  api.post("/auth/account/change-email", { new_email: newEmail }).then((r) => r.data);

export const verifyEmailChange = (token) =>
  api.post("/auth/account/verify-email-change", { token }).then((r) => r.data);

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

// ---- Analytics Token (Phase 10.2B-4 frontend integration) ----

export const connectBroker = (broker, apiKey, apiSecret, redirectUri, displayLabel) =>
  api
    .post("/auth/connect", {
      broker,
      api_key: apiKey,
      api_secret: apiSecret,
      redirect_uri: redirectUri,      display_label: displayLabel,
    })
    .then((r) => r.data);

export const connectAnalyticsToken = (analyticsToken, broker = "UPSTOX") =>
  api
    .post("/auth/connect-analytics-token", { broker, analytics_token: analyticsToken })
    .then((r) => r.data);

export const getAnalyticsTokenStatus = (broker = "UPSTOX") =>
  api.get("/auth/analytics-token/status", { params: { broker } }).then((r) => r.data);

export const removeAnalyticsToken = (broker = "UPSTOX") =>
  api.delete("/auth/analytics-token", { params: { broker } }).then((r) => r.data);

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

// ---- Issue #160: paper After Market Orders (AMO) ----
// AMO is a PAPER-ONLY order timing. A queued AMO lives in StrikeNova's own
// durable queue and is simulated at the next verified INDEX_DERIVATIVES
// session; it is never sent to Upstox or any exchange, and no position, cash
// or journal row exists until a simulated fill.

export const getAmoNextSession = () =>
  api.get("/paper/amo-orders/next-session").then((r) => r.data);

export const queueAmoOrder = (payload) =>
  api.post("/paper/amo-orders", payload).then((r) => r.data);

export const getAmoOrders = (params = {}) =>
  api.get("/paper/amo-orders", { params }).then((r) => r.data);

export const cancelAmoOrder = (amoId) =>
  api.post(`/paper/amo-orders/${amoId}/cancel`).then((r) => r.data);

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

// WebSocket connections automatically include the HttpOnly strikenova_session cookie.
// No subprotocol is needed — the backend reads the session from the cookie.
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

