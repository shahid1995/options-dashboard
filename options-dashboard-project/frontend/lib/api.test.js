import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { isAuthError, chainWsUrl, chainWsProtocols, submitPaperFill, closePaperLeg, getPaperJournal, getMarketStatus, getPaperAnalytics, getBrokerProfile, api, getStrategyTemplates, createStrategyTemplate, updateStrategyTemplate, duplicateStrategyTemplate, deleteStrategyTemplate, registerEmail, loginEmail, verifyEmail, resendVerification, requestClaim, completeClaim, loginGoogle, linkGoogle, getMe, logoutUser, connectBroker, startBrokerConnect, connectAnalyticsToken, getAnalyticsTokenStatus, removeAnalyticsToken, getCsrfToken, setCsrfToken, clearCsrfToken, forgotPassword, resetPassword, changePassword, getMfaStatus, enrollMfa, enableMfa, disableMfa, regenerateRecoveryCodes, verifyMfa, getSessions, revokeSession, logoutAll, stepUp } from "./api";

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_API_URL", "http://localhost:8000");
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("isAuthError", () => {
  it("is true for axios errors with a 401 response", () => {
    expect(isAuthError({ response: { status: 401 } })).toBe(true);
  });

  it("is false for other statuses and shapeless errors", () => {
    expect(isAuthError({ response: { status: 502 } })).toBe(false);
    expect(isAuthError(new Error("network"))).toBe(false);
    expect(isAuthError(null)).toBe(false);
  });
});

describe("chainWsUrl", () => {
  it("derives the WebSocket URL from the API base and encodes the expiry", () => {
    expect(chainWsUrl("NIFTY", "2026-08-27")).toBe("ws://localhost:8000/chains/ws/NIFTY?expiry_date=2026-08-27"); // nosemgrep: javascript.lang.security.detect-insecure-websocket.detect-insecure-websocket
  });

  it("maps https to wss", () => {
    vi.stubEnv("NEXT_PUBLIC_API_URL", "https://api.example.com");
    expect(chainWsUrl("BANKNIFTY", "2026-08-27")).toBe("wss://api.example.com/chains/ws/BANKNIFTY?expiry_date=2026-08-27");
  });
});

describe("paper journal api", () => {
  it("posts an executed fill to /paper/fills", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { id: 1 } });
    const order = { symbol: "NIFTY", strategy_tag: "Long Call", legs: [] };
    await submitPaperFill(order);
    expect(spy).toHaveBeenCalledWith("/paper/fills", order);
    spy.mockRestore();
  });

  it("posts a leg close with the exit price", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { status: "closed" } });
    await closePaperLeg(7, 3, 45.5);
    expect(spy).toHaveBeenCalledWith("/paper/trades/7/legs/3/close", { exit_price: 45.5 });
    spy.mockRestore();
  });

  it("gets the journal from /paper/journal", async () => {
    const spy = vi.spyOn(api, "get").mockResolvedValue({ data: { account: { balance: 500000 } } });
    await getPaperJournal();
    expect(spy).toHaveBeenCalledWith("/paper/journal");
    spy.mockRestore();
  });

  it("gets the market status from /paper/market-status and normalizes trade_date", async () => {
    const spy = vi.spyOn(api, "get").mockResolvedValue({ data: { status: "open", open: true, source: "upstox", trade_date: "2026-08-14" } });
    const st = await getMarketStatus();
    expect(spy).toHaveBeenCalledWith("/paper/market-status");
    expect(st.status).toBe("open");
    expect(st.tradeDate).toBe("2026-08-14");
    spy.mockRestore();
  });

  it("gets the Phase 5.1 analytics from /paper/analytics with optional filters", async () => {
    const spy = vi.spyOn(api, "get").mockResolvedValue({ data: { performance: { total_completed_trades: 3 } } });
    const result = await getPaperAnalytics({ date_from: "2026-08-01", strategy: "Long Call" });
    expect(spy).toHaveBeenCalledWith("/paper/analytics", {
      params: { date_from: "2026-08-01", strategy: "Long Call" },
    });
    expect(result.performance.total_completed_trades).toBe(3);
    spy.mockRestore();
  });
});

describe("broker profile api (Phase 6.4.1)", () => {
  it("gets the broker profile from /paper/broker/profile", async () => {
    const spy = vi.spyOn(api, "get").mockResolvedValue({
      data: { status: "available", source: "BROKER_REPORTED", profile: { user_id: "UCC12345" } },
    });
    const result = await getBrokerProfile();
    expect(spy).toHaveBeenCalledWith("/paper/broker/profile", { params: {} });
    expect(result.profile.user_id).toBe("UCC12345");
    spy.mockRestore();
  });

  it("passes refresh=true to bypass the backend user-scoped cache", async () => {
    const spy = vi.spyOn(api, "get").mockResolvedValue({ data: { status: "available" } });
    await getBrokerProfile(true);
    expect(spy).toHaveBeenCalledWith("/paper/broker/profile", { params: { refresh: true } });
    spy.mockRestore();
  });
});

describe("strategy template API (Phase 6.7)", () => {
  it("gets templates from /paper/templates", async () => {
    const spy = vi.spyOn(api, "get").mockResolvedValue({ data: [{ id: 1, name: "My Bull" }] });
    const result = await getStrategyTemplates();
    expect(spy).toHaveBeenCalledWith("/paper/templates");
    expect(result).toEqual([{ id: 1, name: "My Bull" }]);
    spy.mockRestore();
  });

  it("creates a template via POST /paper/templates", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { id: 2, name: "New Strategy" } });
    const payload = { name: "New Strategy", symbol: "NIFTY", legs: [] };
    const result = await createStrategyTemplate(payload);
    expect(spy).toHaveBeenCalledWith("/paper/templates", payload);
    expect(result.id).toBe(2);
    spy.mockRestore();
  });

  it("updates a template via PUT /paper/templates/:id", async () => {
    const spy = vi.spyOn(api, "put").mockResolvedValue({ data: { id: 2, name: "Renamed" } });
    const result = await updateStrategyTemplate(2, { name: "Renamed" });
    expect(spy).toHaveBeenCalledWith("/paper/templates/2", { name: "Renamed" });
    expect(result.name).toBe("Renamed");
    spy.mockRestore();
  });

  it("duplicates a template via POST /paper/templates/:id/duplicate", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { id: 3, name: "My Bull (copy)" } });
    const result = await duplicateStrategyTemplate(2, "My Bull (copy)");
    expect(spy).toHaveBeenCalledWith("/paper/templates/2/duplicate", null, { params: { new_name: "My Bull (copy)" } });
    expect(result.id).toBe(3);
    spy.mockRestore();
  });

  it("duplicates without new_name when not provided", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { id: 4 } });
    await duplicateStrategyTemplate(2);
    expect(spy).toHaveBeenCalledWith("/paper/templates/2/duplicate", null, { params: {} });
    spy.mockRestore();
  });

  it("deletes a template via DELETE /paper/templates/:id", async () => {
    const spy = vi.spyOn(api, "delete").mockResolvedValue({ data: { ok: true } });
    const result = await deleteStrategyTemplate(5);
    expect(spy).toHaveBeenCalledWith("/paper/templates/5");
    expect(result.ok).toBe(true);
    spy.mockRestore();
  });
});

describe("auth API (Phase 10.2B-5)", () => {
  it("registers via POST /auth/register", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true, user_id: "u1" } });
    const result = await registerEmail("test@example.com", "password123", "Test User");
    expect(spy).toHaveBeenCalledWith("/auth/register", { email: "test@example.com", password: "password123", display_name: "Test User" });
    expect(result.ok).toBe(true);
    spy.mockRestore();
  });

  it("logs in via POST /auth/login-email (cookie session + CSRF token)", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({
      data: { ok: true, csrf_token: "csrf-123", user: { user_id: "u1" } },
    });
    const result = await loginEmail("test@example.com", "password123");
    expect(spy).toHaveBeenCalledWith("/auth/login-email", { email: "test@example.com", password: "password123" });
    expect(result.csrf_token).toBe("csrf-123");
    expect(result.session_id).toBeUndefined();
    spy.mockRestore();
  });

  it("verifies email via POST /auth/verify-email", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true } });
    await verifyEmail("verify-token");
    expect(spy).toHaveBeenCalledWith("/auth/verify-email", { token: "verify-token" });
    spy.mockRestore();
  });

  it("resends verification via POST /auth/resend-verification", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true } });
    await resendVerification("test@example.com");
    expect(spy).toHaveBeenCalledWith("/auth/resend-verification", { email: "test@example.com" });
    spy.mockRestore();
  });

  it("requests account claim via POST /auth/claim/request", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true } });
    await requestClaim("test@example.com");
    expect(spy).toHaveBeenCalledWith("/auth/claim/request", { email: "test@example.com" });
    spy.mockRestore();
  });

  it("completes account claim via POST /auth/claim/complete", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true } });
    await completeClaim("claim-token", "newpassword123");
    expect(spy).toHaveBeenCalledWith("/auth/claim/complete", {
      token: "claim-token",
      new_password: "newpassword123",
    });
    spy.mockRestore();
  });

  it("logs in with Google via POST /auth/google with state", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true } });
    await loginGoogle("id-token", "signed-state");
    expect(spy).toHaveBeenCalledWith("/auth/google", {
      credential: "id-token",
      state: "signed-state",
    });
    spy.mockRestore();
  });

  it("links Google via POST /auth/google/link", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true, linked: true } });
    await linkGoogle("id-token", "signed-state");
    expect(spy).toHaveBeenCalledWith("/auth/google/link", {
      credential: "id-token",
      state: "signed-state",
    });
    spy.mockRestore();
  });

  it("gets current user via GET /auth/me", async () => {
    const spy = vi.spyOn(api, "get").mockResolvedValue({ data: { user_id: "u1", email: "test@example.com" } });
    const result = await getMe();
    expect(spy).toHaveBeenCalledWith("/auth/me");
    expect(result.user_id).toBe("u1");
    spy.mockRestore();
  });

  it("logs out via POST /auth/logout", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true } });
    const result = await logoutUser();
    expect(spy).toHaveBeenCalledWith("/auth/logout");
    expect(result.ok).toBe(true);
    spy.mockRestore();
  });

  it("stores broker credentials via POST /auth/connect", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true, status: "pending" } });
    try {
      const result = await connectBroker("UPSTOX", "key123", "secret456");
      expect(spy).toHaveBeenCalledWith(
        "/auth/connect",
        {
          broker: "UPSTOX",
          api_key: "key123",
          api_secret: "secret456",
          redirect_uri: undefined,
          display_label: undefined,
        },
        {}
      );
      expect(result.status).toBe("pending");
    } finally {
      spy.mockRestore();
    }
  });

  it("stores analytics token via POST /auth/connect-analytics-token", async () => {
    const spy = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true, broker: "UPSTOX" } });
    try {
      const result = await connectAnalyticsToken("atoken123");
      expect(spy).toHaveBeenCalledWith(
        "/auth/connect-analytics-token",
        { broker: "UPSTOX", analytics_token: "atoken123" },
        {}
      );
      expect(result.ok).toBe(true);
    } finally {
      spy.mockRestore();
    }
  });

  it("gets analytics token status via GET /auth/analytics-token/status", async () => {
    const spy = vi.spyOn(api, "get").mockResolvedValue({ data: { has_analytics_token: true, broker: "UPSTOX" } });
    const result = await getAnalyticsTokenStatus();
    expect(spy).toHaveBeenCalledWith("/auth/analytics-token/status", { params: { broker: "UPSTOX" } });
    expect(result.has_analytics_token).toBe(true);
    spy.mockRestore();
  });

  it("removes analytics token via DELETE /auth/analytics-token", async () => {
    const spy = vi.spyOn(api, "delete").mockResolvedValue({ data: { ok: true } });
    const result = await removeAnalyticsToken();
    expect(spy).toHaveBeenCalledWith("/auth/analytics-token", { params: { broker: "UPSTOX" } });
    expect(result.ok).toBe(true);
    spy.mockRestore();
  });
});

describe("CSRF and hardening API helpers", () => {
  const originalAdapter = api.defaults.adapter;
  let seen;

  beforeEach(() => {
    clearCsrfToken();
    seen = [];
    api.defaults.adapter = async (config) => {
      seen.push(config);
      if (config.url === "/auth/csrf") {
        return { data: { csrf_token: "lazy-csrf" }, status: 200, statusText: "OK", headers: {}, config };
      }
      return { data: { ok: true }, status: 200, statusText: "OK", headers: {}, config };
    };
  });

  afterEach(() => {
    api.defaults.adapter = originalAdapter;
    clearCsrfToken();
  });

  it("never sends an X-Session-Id header and keeps WebSocket auth cookie-only", async () => {
    setCsrfToken("csrf-known");
    await api.post("/paper/fills", { amount: 1 });
    const headers = seen[0].headers;
    expect(headers["X-Session-Id"]).toBeUndefined();
    expect(headers["X-CSRF-Token"]).toBe("csrf-known");
    expect(chainWsProtocols()).toBeUndefined();
  });

  it("does not attach a CSRF token to pre-auth exempt endpoints", async () => {
    setCsrfToken("csrf-known");
    await forgotPassword("user@example.com");
    expect(seen).toHaveLength(1);
    expect(seen[0].headers["X-CSRF-Token"]).toBeUndefined();
  });

  it("lazily fetches /auth/csrf when an unsafe request has no token", async () => {
    await changePassword("current-password", "NewSecurePassword123!");
    expect(seen.map((c) => c.url)).toEqual(["/auth/csrf", "/auth/change-password"]);
    expect(seen[1].headers["X-CSRF-Token"]).toBe("lazy-csrf");
  });

  it("captures a rotated csrf_token from a response", async () => {
    setCsrfToken("old-token");
    api.defaults.adapter = async (config) => ({
      data: { ok: true, csrf_token: "fresh-token" },
      status: 200,
      statusText: "OK",
      headers: {},
      config,
    });
    await api.post("/paper/positions/1/exit", {});
    expect(getCsrfToken()).toBe("fresh-token");
  });

  it("clears the in-memory CSRF token on logout", async () => {
    setCsrfToken("csrf-known");
    await logoutUser();
    expect(getCsrfToken()).toBeNull();
    expect(logoutAll).toBeDefined();
  });

  it("calls the password recovery/change endpoints", async () => {
    const post = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true } });
    await forgotPassword("a@example.com");
    expect(post).toHaveBeenCalledWith("/auth/forgot-password", { email: "a@example.com" });
    await resetPassword("reset-token", "FreshPassword123!");
    expect(post).toHaveBeenCalledWith("/auth/reset-password", {
      token: "reset-token",
      new_password: "FreshPassword123!",
    });
    await changePassword("OldPassword123!", "FreshPassword123!");
    expect(post).toHaveBeenCalledWith("/auth/change-password", {
      current_password: "OldPassword123!",
      new_password: "FreshPassword123!",
    });
    post.mockRestore();
  });

  it("calls MFA endpoints with TOTP or recovery factors", async () => {
    const post = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true } });
    try {
      await enrollMfa();
      expect(post).toHaveBeenCalledWith("/auth/mfa/enroll", null, {});
      await enrollMfa("step-1");
      expect(post).toHaveBeenCalledWith("/auth/mfa/enroll", null, {
        headers: { "X-Step-Up-Token": "step-1" },
      });
      await enableMfa("123456", "step-2");
      expect(post).toHaveBeenCalledWith(
        "/auth/mfa/enable",
        { code: "123456" },
        { headers: { "X-Step-Up-Token": "step-2" } }
      );
      await disableMfa({ password: "pw", code: "123456" }, "step-3");
      expect(post).toHaveBeenCalledWith(
        "/auth/mfa/disable",
        { password: "pw", code: "123456" },
        { headers: { "X-Step-Up-Token": "step-3" } }
      );
      await regenerateRecoveryCodes("step-4");
      expect(post).toHaveBeenCalledWith("/auth/mfa/recovery-codes/regenerate", null, {
        headers: { "X-Step-Up-Token": "step-4" },
      });
      await verifyMfa("challenge-1", { code: "123456" });
      expect(post).toHaveBeenCalledWith("/auth/mfa/verify", {
        challenge_token: "challenge-1",
        code: "123456",
      });
      await verifyMfa("challenge-2", { recoveryCode: "RECOVERY-CODE" });
      expect(post).toHaveBeenCalledWith("/auth/mfa/verify", {
        challenge_token: "challenge-2",
        recovery_code: "RECOVERY-CODE",
      });
    } finally {
      post.mockRestore();
    }
  });

  it("calls session inventory endpoints", async () => {
    const get = vi.spyOn(api, "get").mockResolvedValue({ data: { sessions: [] } });
    const del = vi.spyOn(api, "delete").mockResolvedValue({ data: { ok: true } });
    const post = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true } });
    await getMfaStatus();
    expect(get).toHaveBeenCalledWith("/auth/mfa/status");
    await getSessions();
    expect(get).toHaveBeenCalledWith("/auth/sessions");
    await revokeSession(7);
    expect(del).toHaveBeenCalledWith("/auth/sessions/7");
    await logoutAll();
    expect(post).toHaveBeenCalledWith("/auth/logout-all");
    get.mockRestore();
    del.mockRestore();
    post.mockRestore();
  });
});

describe("step-up and BYO broker OAuth API helpers", () => {
  it("requests a step-up proof with purpose and factor material", async () => {
    const post = vi.spyOn(api, "post").mockResolvedValue({
      data: { ok: true, step_up_token: "proof", purpose: "broker_credentials", expires_in: 300 },
    });
    try {
      const result = await stepUp("broker_credentials", { password: "pw" });
      expect(post).toHaveBeenCalledWith("/auth/step-up", {
        purpose: "broker_credentials",
        password: "pw",
      });
      expect(result.step_up_token).toBe("proof");
      await stepUp("mfa_disable", { password: "pw", recoveryCode: "rc" });
      expect(post).toHaveBeenCalledWith("/auth/step-up", {
        purpose: "mfa_disable",
        password: "pw",
        recovery_code: "rc",
      });
    } finally {
      post.mockRestore();
    }
  });

  it("sends the step-up proof only via the X-Step-Up-Token header", async () => {
    const post = vi.spyOn(api, "post").mockResolvedValue({ data: { ok: true } });
    const del = vi.spyOn(api, "delete").mockResolvedValue({ data: { ok: true } });
    try {
      await connectBroker("UPSTOX", "k", "s", undefined, undefined, "tok-1");
      expect(post).toHaveBeenCalledWith(
        "/auth/connect",
        expect.objectContaining({ broker: "UPSTOX", api_key: "k" }),
        { headers: { "X-Step-Up-Token": "tok-1" } }
      );
      expect(JSON.stringify(post.mock.calls[0][1])).not.toContain("tok-1");

      await connectAnalyticsToken("atoken", "UPSTOX", "tok-2");
      expect(post).toHaveBeenCalledWith(
        "/auth/connect-analytics-token",
        { broker: "UPSTOX", analytics_token: "atoken" },
        { headers: { "X-Step-Up-Token": "tok-2" } }
      );
      expect(JSON.stringify(post.mock.calls[1][1])).not.toContain("tok-2");

      await removeAnalyticsToken("UPSTOX", "tok-3");
      expect(del).toHaveBeenCalledWith("/auth/analytics-token", {
        params: { broker: "UPSTOX" },
        headers: { "X-Step-Up-Token": "tok-3" },
      });
    } finally {
      post.mockRestore();
      del.mockRestore();
    }
  });

  it("starts authenticated BYO broker OAuth via POST /auth/broker/connect/start", async () => {
    const post = vi.spyOn(api, "post").mockResolvedValue({
      data: { ok: true, authorization_url: "https://api.upstox.com/v2/login/authorization/dialog" },
    });
    try {
      const result = await startBrokerConnect("UPSTOX", "/settings", "tok-4");
      expect(post).toHaveBeenCalledWith(
        "/auth/broker/connect/start",
        { broker: "UPSTOX", return_path: "/settings" },
        { headers: { "X-Step-Up-Token": "tok-4" } }
      );
      expect(result.authorization_url).toContain("upstox");
    } finally {
      post.mockRestore();
    }
  });
});
