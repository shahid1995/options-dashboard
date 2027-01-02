"use client";
import { useState, useEffect, useCallback, useRef } from "react";
import { C, useIsMobile } from "@/lib/ui";
import { useAuth } from "@/lib/useAuth";
import PageHeader from "@/components/app/PageHeader";
import { ErrorState, Notice } from "@/components/app/DataState";
import { ANALYTICS_TOKEN_STATES, analyticsTokenState } from "@/lib/analyticsToken";
import {
  loginUrl,
  connectBroker,
  connectAnalyticsToken,
  getAnalyticsTokenStatus,
  removeAnalyticsToken,
} from "@/lib/api";

/**
 * Phase 10.2B-5 — Settings / Account verification page (polished UX).
 *
 * Minimal UI to manually verify:
 * - Login state and user identity
 * - Broker connection (BYOB credentials)
 * - Analytics Token status
 *
 * Does NOT redesign the application. Does NOT expose tokens or credentials.
 */

// ─── Shared styles ─────────────────────────────────────────────────────────

const card = {
  background: C.surface,
  border: `1px solid ${C.border}`,
  borderRadius: 12,
  padding: 20,
  marginBottom: 16,
};

const sectionTitle = {
  fontSize: 11,
  fontWeight: 800,
  letterSpacing: 1,
  color: C.muted,
  textTransform: "uppercase",
};

const inputBase = {
  width: "100%",
  background: C.surface2,
  border: `1px solid ${C.border}`,
  borderRadius: 8,
  padding: "10px 14px",
  fontSize: 13,
  color: C.text,
  outline: "none",
  transition: "border-color 0.15s",
  fontFamily: "inherit",
  boxSizing: "border-box",
};

const btnPrimary = {
  width: "100%",
  fontSize: 13,
  fontWeight: 700,
  color: "#0B0E14",
  background: C.gold,
  border: "none",
  borderRadius: 8,
  padding: "10px 20px",
  cursor: "pointer",
  fontFamily: "inherit",
  letterSpacing: 0.3,
};

const btnOutline = {
  width: "100%",
  fontSize: 13,
  fontWeight: 700,
  color: C.gold,
  background: "transparent",
  border: `1px solid ${C.gold}55`,
  borderRadius: 8,
  padding: "10px 20px",
  cursor: "pointer",
  fontFamily: "inherit",
  letterSpacing: 0.3,
};

const btnDanger = {
  fontSize: 12,
  fontWeight: 700,
  color: C.red,
  background: "rgba(225,82,82,0.08)",
  border: `1px solid ${C.red}44`,
  borderRadius: 8,
  padding: "8px 16px",
  cursor: "pointer",
  fontFamily: "inherit",
};

const divider = {
  display: "flex",
  alignItems: "center",
  gap: 12,
  margin: "16px 0",
  fontSize: 11,
  color: C.faint,
  letterSpacing: 0.5,
};

const dividerLine = {
  flex: 1,
  height: 1,
  background: C.border,
};

// ─── Helpers ───────────────────────────────────────────────────────────────

function StatusChip({ active, label }) {
  return (
    <span
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 5,
        fontSize: 10,
        fontWeight: 700,
        letterSpacing: 0.5,
        color: active ? C.green : C.red,
        background: active ? "rgba(76,175,125,0.1)" : "rgba(225,82,82,0.1)",
        border: `1px solid ${active ? "rgba(76,175,125,0.25)" : "rgba(225,82,82,0.25)"}`,
        borderRadius: 999,
        padding: "3px 10px",
        whiteSpace: "nowrap",
      }}
    >
      <span
        style={{
          width: 6,
          height: 6,
          borderRadius: 3,
          background: active ? C.green : C.red,
          flexShrink: 0,
        }}
      />
      {label}
    </span>
  );
}

function InfoTile({ label, value, color }) {
  if (value == null || value === "") return null;
  return (
    <div
      style={{
        background: C.surface2,
        border: `1px solid ${C.border}`,
        borderRadius: 8,
        padding: "10px 12px",
        minWidth: 0,
      }}
    >
      <div style={{ fontSize: 9, letterSpacing: 1, color: C.faint, marginBottom: 3 }}>
        {label}
      </div>
      <div
        style={{
          fontSize: 12.5,
          fontWeight: 700,
          color: color || C.text,
          wordBreak: "break-word",
          lineHeight: 1.3,
        }}
      >
        {String(value)}
      </div>
    </div>
  );
}

function FlashMessage({ text, isError }) {
  if (!text) return null;
  return (
    <div
      style={{
        fontSize: 12,
        padding: "8px 12px",
        borderRadius: 8,
        color: isError ? C.red : C.green,
        background: isError ? "rgba(225,82,82,0.08)" : "rgba(76,175,125,0.08)",
        border: `1px solid ${isError ? "rgba(225,82,82,0.2)" : "rgba(76,175,125,0.2)"}`,
        lineHeight: 1.4,
      }}
    >
      {text}
    </div>
  );
}

// ─── Auth form (logged out) ────────────────────────────────────────────────

function AuthForm({ authLogin, authRegister, authError, clearAuthError }) {
  const [mode, setMode] = useState("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState(null);
  const [isError, setIsError] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setLoading(true);
    setMessage(null);
    setIsError(false);
    try {
      if (mode === "register") {
        await authRegister(email, password, displayName);
        setMessage("Account created. You can now sign in.");
        setMode("login");
        setPassword("");
      } else {
        await authLogin(email, password);
      }
    } catch (err) {
      setMessage(err.message);
      setIsError(true);
    } finally {
      setLoading(false);
    }
  };

  const toggleMode = () => {
    setMode((m) => (m === "login" ? "register" : "login"));
    setMessage(null);
    setIsError(false);
    clearAuthError?.();
  };

  return (
    <div
      style={{
        maxWidth: 400,
        margin: "40px auto 0",
      }}
    >
      {/* Brand header */}
      <div style={{ textAlign: "center", marginBottom: 28 }}>
        <div
          style={{
            width: 40,
            height: 40,
            borderRadius: 10,
            background: C.gold,
            color: "#0B0E14",
            display: "inline-grid",
            placeItems: "center",
            fontWeight: 900,
            fontSize: 15,
            letterSpacing: -0.5,
            marginBottom: 12,
          }}
        >
          OD
        </div>
        <div style={{ fontSize: 16, fontWeight: 800, color: C.text, letterSpacing: 0.5 }}>
          Options Dashboard
        </div>
        <div style={{ fontSize: 11, color: C.faint, letterSpacing: 1, marginTop: 2 }}>
          NSE · BSE INDEX OPTIONS
        </div>
      </div>

      {/* Auth card */}
      <div style={card}>
        {/* Mode toggle */}
        <div
          style={{
            display: "flex",
            background: C.surface2,
            borderRadius: 8,
            padding: 3,
            marginBottom: 20,
            border: `1px solid ${C.border}`,
          }}
        >
          {["login", "register"].map((m) => (
            <button
              key={m}
              onClick={() => {
                setMode(m);
                setMessage(null);
                setIsError(false);
                clearAuthError?.();
              }}
              style={{
                flex: 1,
                fontSize: 12,
                fontWeight: 700,
                letterSpacing: 0.3,
                padding: "8px 0",
                borderRadius: 6,
                border: "none",
                cursor: "pointer",
                fontFamily: "inherit",
                transition: "all 0.15s",
                background: mode === m ? C.gold : "transparent",
                color: mode === m ? "#0B0E14" : C.muted,
              }}
            >
              {m === "login" ? "Sign In" : "Create Account"}
            </button>
          ))}
        </div>

        {/* Form */}
        <form onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          {mode === "register" && (
            <input
              type="text"
              placeholder="Display name (optional)"
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              style={inputBase}
              onFocus={(e) => { e.target.style.borderColor = C.gold; }}
              onBlur={(e) => { e.target.style.borderColor = C.border; }}
            />
          )}
          <input
            type="email"
            placeholder="Email address"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
            style={inputBase}
            onFocus={(e) => { e.target.style.borderColor = C.gold; }}
            onBlur={(e) => { e.target.style.borderColor = C.border; }}
          />
          <input
            type="password"
            placeholder="Password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            minLength={8}
            style={inputBase}
            onFocus={(e) => { e.target.style.borderColor = C.gold; }}
            onBlur={(e) => { e.target.style.borderColor = C.border; }}
          />

          <FlashMessage text={message || authError || null} isError={isError || !!authError} />

          <button
            type="submit"
            disabled={loading}
            style={{ ...btnPrimary, opacity: loading ? 0.6 : 1 }}
          >
            {loading ? "Working…" : mode === "login" ? "Sign In" : "Create Account"}
          </button>
        </form>

        {/* Divider */}
        <div style={divider}>
          <div style={dividerLine} />
          <span>or connect with</span>
          <div style={dividerLine} />
        </div>

        {/* Upstox OAuth */}
        <a
          href={loginUrl()}
          style={{
            ...btnOutline,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: 8,
            textDecoration: "none",
          }}
        >
          <span style={{ fontSize: 14 }}>🔗</span>
          Connect with Upstox
        </a>
      </div>

      {/* Footer */}
      <div style={{ textAlign: "center", fontSize: 11, color: C.faint, marginTop: 4 }}>
        {mode === "login" ? (
          <>
            Don&apos;t have an account?{" "}
            <button onClick={toggleMode} style={{ color: C.gold, background: "none", border: "none", cursor: "pointer", fontSize: 11, fontFamily: "inherit" }}>
              Create one
            </button>
          </>
        ) : (
          <>
            Already have an account?{" "}
            <button onClick={toggleMode} style={{ color: C.gold, background: "none", border: "none", cursor: "pointer", fontSize: 11, fontFamily: "inherit" }}>
              Sign in
            </button>
          </>
        )}
      </div>
    </div>
  );
}

// ─── Account section ───────────────────────────────────────────────────────

export function AccountSection({ user, onLogout }) {
  return (
    <div style={card}>
      {/* Header row */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          marginBottom: 16,
        }}
      >
        <div style={sectionTitle}>Account</div>
        <button onClick={onLogout} style={btnDanger}>
          Sign Out
        </button>
      </div>

      {/* Info grid */}
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(140px, 1fr))",
          gap: 8,
          marginBottom: 8,
        }}
      >
        <InfoTile label="EMAIL" value={user.email} />
        <InfoTile
          label="STATUS"
          value={user.status?.toUpperCase()}
          color={user.status === "active" ? C.green : C.red}
        />
        <InfoTile label="SOURCE" value={user.identity_source?.toUpperCase()} />
        <InfoTile label="DISPLAY NAME" value={user.display_name} />
        <InfoTile label="USER ID" value={user.user_id} />
        <InfoTile
          label="LAST LOGIN"
          value={
            user.last_login_at
              ? new Date(user.last_login_at).toLocaleString("en-IN", {
                  day: "2-digit",
                  month: "short",
                  hour: "2-digit",
                  minute: "2-digit",
                })
              : null
          }
        />
      </div>

      <div style={{ fontSize: 9, color: C.faint, letterSpacing: 0.4, marginTop: 4 }}>
        SESSION-SCOPED · NO TOKENS OR CREDENTIALS EXPOSED
      </div>
    </div>
  );
}

// ─── Broker connection section ─────────────────────────────────────────────

export function BrokerSection({ connected = null, onStatusChange } = {}) {
  const [apiKey, setApiKey] = useState("");
  const [apiSecret, setApiSecret] = useState("");
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState(null);
  const [isError, setIsError] = useState(false);

  const handleConnect = async (e) => {
    e.preventDefault();
    setLoading(true);
    setMessage(null);
    setIsError(false);
    try {
      const result = await connectBroker("UPSTOX", apiKey, apiSecret);
      setMessage(`Credentials stored. Status: ${result.status}`);
      setApiKey("");
      setApiSecret("");
      onStatusChange?.();
    } catch (err) {
      setMessage(err?.response?.data?.detail || err.message || "Failed to store credentials");
      setIsError(true);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div style={card}>
      {/* Header */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          marginBottom: 16,
        }}
      >
        <div style={sectionTitle}>Broker Connection</div>
        {connected === null ? (
          <span style={{ fontSize: 10, fontWeight: 700, letterSpacing: 0.5, color: C.faint }}>STATUS UNAVAILABLE</span>
        ) : connected ? (
          <StatusChip active label="CONNECTED" />
        ) : (
          <StatusChip active={false} label="NOT CONNECTED" />
        )}
      </div>

      {/* Broker card */}
      <div
        style={{
          background: C.surface2,
          border: `1px solid ${C.border}`,
          borderRadius: 10,
          padding: 14,
          marginBottom: 14,
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 4 }}>
          <span style={{ fontSize: 16 }}>🔗</span>
          <div>
            <div style={{ fontSize: 13, fontWeight: 700, color: C.text }}>Upstox</div>
            <div style={{ fontSize: 11, color: C.muted }}>OAuth connection · Trading + Market Data</div>
          </div>
        </div>
      </div>

      {/* Credentials form */}
      <form onSubmit={handleConnect} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <input
          type="text"
          placeholder="API Key"
          value={apiKey}
          onChange={(e) => setApiKey(e.target.value)}
          required
          style={inputBase}
          onFocus={(e) => { e.target.style.borderColor = C.gold; }}
          onBlur={(e) => { e.target.style.borderColor = C.border; }}
        />
        <input
          type="password"
          placeholder="API Secret"
          value={apiSecret}
          onChange={(e) => setApiSecret(e.target.value)}
          required
          style={inputBase}
          onFocus={(e) => { e.target.style.borderColor = C.gold; }}
          onBlur={(e) => { e.target.style.borderColor = C.border; }}
        />

        <FlashMessage text={message} isError={isError} />

        <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
          <button
            type="submit"
            disabled={loading}
            style={{ ...btnPrimary, flex: "1 1 160px", opacity: loading ? 0.6 : 1 }}
          >
            {loading ? "Storing…" : "Store Credentials"}
          </button>
          <a
            href={loginUrl()}
            style={{
              ...btnOutline,
              flex: "1 1 160px",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              gap: 6,
              textDecoration: "none",
            }}
          >
            Connect via OAuth →
          </a>
        </div>
      </form>

      <div style={{ fontSize: 9, color: C.faint, letterSpacing: 0.4, marginTop: 10 }}>
        CREDENTIALS ENCRYPTED AT REST · NEVER LOGGED OR EXPOSED · BYOB ARCHITECTURE
      </div>
    </div>
  );
}

// ─── Analytics Token section ───────────────────────────────────────────────

export function AnalyticsTokenSection({ onStatusChange } = {}) {
  const [tokenStatus, setTokenStatus] = useState(null);
  const [tokenInput, setTokenInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [statusLoading, setStatusLoading] = useState(false);
  const [statusError, setStatusError] = useState(null);
  const [message, setMessage] = useState(null);
  const [isError, setIsError] = useState(false);

  const requestIdRef = useRef(0);
  const mountedRef = useRef(false);

  useEffect(() => {
    // Set on every setup, not only the initial render. React Strict Mode
    // replays setup -> cleanup -> setup in development, and the effect must
    // be marked mounted again after the replay.
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const checkStatus = useCallback(async () => {
    const requestId = ++requestIdRef.current;
    setStatusLoading(true);
    setStatusError(null);
    try {
      const result = await getAnalyticsTokenStatus();
      if (!mountedRef.current || requestId !== requestIdRef.current) return;
      if (result === null || result === undefined) {
        // An empty response is not proof that no token exists. Keep the
        // last confirmed status and surface a safe unverified indication.
        setStatusError(
          "Analytics Token status could not be verified. The previous status is retained."
        );
        return;
      }
      setTokenStatus(result);
      setStatusError(null);
    } catch (err) {
      if (!mountedRef.current || requestId !== requestIdRef.current) return;
      // Keep the last confirmed status; surface the refresh failure separately.
      setStatusError(err?.response?.data?.detail || err?.message || "Could not check analytics token status");
    } finally {
      if (mountedRef.current && requestId === requestIdRef.current) {
        setStatusLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    checkStatus();
  }, [checkStatus]);

  const invalidateStatusRead = () => {
    // Invalidate any in-flight status read so it cannot overwrite the mutation.
    requestIdRef.current += 1;
    setStatusLoading(false);
  };

  const handleStore = async (e) => {
    e.preventDefault();
    invalidateStatusRead();
    setLoading(true);
    setMessage(null);
    setIsError(false);
    try {
      const result = await connectAnalyticsToken(tokenInput);
      // Only accept the save response as confirmed state when it satisfies
      // the expected contract. Never synthesize a verified CONNECTED state
      // from an incomplete/malformed response.
      if (result && typeof result.has_analytics_token === "boolean") {
        setTokenStatus(result);
        setMessage("Analytics Token stored successfully.");
      } else {
        // Preserve the last known valid state; refresh authoritative status.
        setMessage(
          "Analytics Token saved, but the response could not be verified. Status refreshed."
        );
        setIsError(true);
      }
      setTokenInput("");
      void checkStatus();
      onStatusChange?.();
    } catch (err) {
      setMessage(err?.response?.data?.detail || err.message || "Failed to store token");
      setIsError(true);
      // A failed save can have invalidated an accurate initial read. Refresh
      // again so an existing token is not left looking unknown.
      void checkStatus();
    } finally {
      setLoading(false);
    }
  };

  const handleRemove = async () => {
    invalidateStatusRead();
    setLoading(true);
    setMessage(null);
    setIsError(false);
    try {
      await removeAnalyticsToken("UPSTOX", tokenStatus?.connection_id || null);
      setTokenStatus({ has_analytics_token: false, valid: false, status: "not_connected" });
      setMessage("Analytics Token removed.");
      void checkStatus();
      onStatusChange?.();
    } catch (err) {
      setMessage(err?.response?.data?.detail || err.message || "Failed to remove token");
      setIsError(true);
      void checkStatus();
    } finally {
      setLoading(false);
    }
  };

  const hasToken = tokenStatus === null ? null : tokenStatus.has_analytics_token === true;
  const tokenState = analyticsTokenState(tokenStatus);
  const stateLabel = tokenStatus === null
    ? null
    : tokenState === ANALYTICS_TOKEN_STATES.CONNECTED
      ? "CONNECTED"
      : tokenState === ANALYTICS_TOKEN_STATES.INVALID
        ? "INVALID"
        : tokenState === ANALYTICS_TOKEN_STATES.ENTITLEMENT
          ? "NO ACCESS"
          : tokenState === ANALYTICS_TOKEN_STATES.FORBIDDEN
            ? "ACCESS DENIED"
            : tokenState === ANALYTICS_TOKEN_STATES.UNVERIFIED
            ? "UNVERIFIED"
            : "NOT CONNECTED";
  const statusLabel = statusError
    ? hasToken === null
      ? "STATUS UNAVAILABLE"
      : stateLabel
    : hasToken === null
      ? "CHECKING…"
      : stateLabel;

  return (
    <div style={card}>
      {/* Header */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          marginBottom: 14,
        }}
      >
        <div style={sectionTitle}>Analytics Token</div>
        <StatusChip
          active={tokenState === ANALYTICS_TOKEN_STATES.CONNECTED}
          label={statusLabel}
        />
      </div>

      {statusError ? (
        <div
          role="alert"
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 8,
            flexWrap: "wrap",
            fontSize: 11.5,
            color: C.red,
            background: "rgba(228,90,90,0.08)",
            border: "1px solid rgba(228,90,90,0.25)",
            borderRadius: 8,
            padding: "8px 10px",
            marginBottom: 12,
          }}
        >
          <span>{statusError}</span>
          <button
            type="button"
            onClick={() => { void checkStatus(); }}
            disabled={statusLoading}
            style={{ ...btnOutline, padding: "3px 10px", fontSize: 11 }}
          >
            {statusLoading ? "Checking…" : "Retry"}
          </button>
        </div>
      ) : null}

      {tokenState === ANALYTICS_TOKEN_STATES.CONNECTED && (
        <div>
          <div style={{ fontSize: 12, color: C.muted, marginBottom: 12, lineHeight: 1.5 }}>
            Your Upstox Analytics Token is verified and used for read-only market data
            (quotes and option chains). Optional background GEX capture also uses it when
            enabled on the server.
          </div>
          <button onClick={handleRemove} disabled={loading} style={{ ...btnDanger, opacity: loading ? 0.6 : 1 }}>
            {loading ? "Removing…" : "Remove Analytics Token"}
          </button>
        </div>
      )}

      {tokenState === ANALYTICS_TOKEN_STATES.UNVERIFIED && (
        <div>
          <div style={{ fontSize: 12, color: C.warning, marginBottom: 12, lineHeight: 1.5 }}>
            {tokenStatus?.message || "A token is stored, but Upstox validity could not be confirmed right now."}{" "}
            Market data requests will still be attempted with the stored token.
          </div>
          {message ? (
            <div style={{ marginBottom: 10 }}>
              <FlashMessage text={message} isError={isError} />
            </div>
          ) : null}
          <button onClick={handleRemove} disabled={loading} style={{ ...btnDanger, opacity: loading ? 0.6 : 1 }}>
            {loading ? "Removing…" : "Remove Analytics Token"}
          </button>
        </div>
      )}

      {(tokenStatus === null || tokenState === ANALYTICS_TOKEN_STATES.NOT_CONNECTED || tokenState === ANALYTICS_TOKEN_STATES.INVALID || tokenState === ANALYTICS_TOKEN_STATES.ENTITLEMENT || tokenState === ANALYTICS_TOKEN_STATES.FORBIDDEN) && (
        <form onSubmit={handleStore} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          {tokenState === ANALYTICS_TOKEN_STATES.INVALID || tokenState === ANALYTICS_TOKEN_STATES.ENTITLEMENT || tokenState === ANALYTICS_TOKEN_STATES.FORBIDDEN ? (
            <div style={{ fontSize: 12, color: C.red, marginBottom: 2, lineHeight: 1.5 }}>
              {tokenStatus?.message || (tokenState === ANALYTICS_TOKEN_STATES.ENTITLEMENT
                ? "Upstox refused market-data access because the account does not have the required plan entitlement."
                : tokenState === ANALYTICS_TOKEN_STATES.FORBIDDEN
                  ? "Upstox returned HTTP 403 (access denied) for this token. Check the token and app permissions."
                  : "Upstox rejected the stored Analytics Token. Replace it with a valid token.")}
            </div>
          ) : (
            <div style={{ fontSize: 12, color: C.muted, marginBottom: 2, lineHeight: 1.5 }}>
              Store your Upstox Analytics Token for read-only market data access (1-year validity).
              The token is verified with Upstox before it is saved.
            </div>
          )}
          <input
            type="password"
            placeholder="Analytics Token"
            value={tokenInput}
            onChange={(e) => setTokenInput(e.target.value)}
            required
            style={inputBase}
            onFocus={(e) => { e.target.style.borderColor = C.gold; }}
            onBlur={(e) => { e.target.style.borderColor = C.border; }}
          />
          <FlashMessage text={message} isError={isError} />
          <button
            type="submit"
            disabled={loading}
            style={{ ...btnPrimary, opacity: loading ? 0.6 : 1 }}
          >
            {loading ? "Storing…" : tokenState === ANALYTICS_TOKEN_STATES.INVALID || tokenState === ANALYTICS_TOKEN_STATES.ENTITLEMENT || tokenState === ANALYTICS_TOKEN_STATES.FORBIDDEN ? "Replace Analytics Token" : "Store Analytics Token"}
          </button>
          {(tokenState === ANALYTICS_TOKEN_STATES.INVALID || tokenState === ANALYTICS_TOKEN_STATES.ENTITLEMENT || tokenState === ANALYTICS_TOKEN_STATES.FORBIDDEN) && (
            <button
              type="button"
              onClick={handleRemove}
              disabled={loading}
              style={{ ...btnDanger, alignSelf: "flex-start", opacity: loading ? 0.6 : 1 }}
            >
              {loading ? "Removing…" : "Remove Analytics Token"}
            </button>
          )}
        </form>
      )}

      {message && tokenState === ANALYTICS_TOKEN_STATES.CONNECTED && (
        <div style={{ marginTop: 10 }}>
          <FlashMessage text={message} isError={isError} />
        </div>
      )}

      <div style={{ fontSize: 9, color: C.faint, letterSpacing: 0.4, marginTop: 10 }}>
        READ-ONLY · 1-YEAR VALIDITY · ENCRYPTED AT REST · NEVER EXPOSED IN UI/LOGS
      </div>
    </div>
  );
}

// ─── Main Settings page ────────────────────────────────────────────────────

function SettingsSectionLabel({ children, hint }) {
  return (
    <div style={{ margin: "18px 0 8px" }}>
      <div style={{ fontSize: 11, fontWeight: 800, letterSpacing: 1, textTransform: "uppercase", color: C.muted }}>
        {children}
      </div>
      {hint ? <div style={{ fontSize: 12, color: C.faint, marginTop: 3, lineHeight: 1.55 }}>{hint}</div> : null}
    </div>
  );
}

export default function SettingsPage() {
  const { user, loading, isLoggedIn, login, register, logout, clearAuthError, sessionError, authError, logoutError, error, accountInactive, refresh } = useAuth();
  const isMobile = useIsMobile();

  if (loading) {
    return (
      <div style={{ maxWidth: 760 }}>
        <div style={{ textAlign: "center", padding: "60px 20px", color: C.muted, fontSize: 13 }}>
          Checking authentication…
        </div>
      </div>
    );
  }

  return (
    <div style={{ maxWidth: 820 }}>
      <PageHeader
        eyebrow="Account"
        title="Settings"
        purpose="Your StrikeNova account, security and connection preferences."
        isMobile={isMobile}
        breadcrumb={[{ label: "Home", href: "/dashboard" }, { label: "Settings" }]}
      />

      {accountInactive ? (
        <ErrorState
          title="Your account is not active"
          message="Your StrikeNova account is not active. Protected pages are unavailable. Retry after the account is reactivated."
          onRetry={refresh}
        />
      ) : !isLoggedIn && sessionError ? (
        <ErrorState
          title="Could not check your session"
          message={sessionError}
          onRetry={refresh}
        />
      ) : !isLoggedIn ? (
        <AuthForm authLogin={login} authRegister={register} authError={authError} clearAuthError={clearAuthError} />
      ) : (
        <>
          {sessionError ? (
            <div style={{ marginBottom: 16 }}>
              <Notice tone="negative" icon="alert">
                <span style={{ display: "inline-flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                  {sessionError}
                  <button
                    type="button"
                    onClick={refresh}
                    style={{
                      fontSize: 11.5,
                      fontWeight: 700,
                      color: C.gold,
                      background: C.strategyDim,
                      border: "1px solid rgba(201,161,90,0.4)",
                      borderRadius: 6,
                      padding: "4px 10px",
                      cursor: "pointer",
                      fontFamily: "inherit",
                    }}
                  >
                    Retry
                  </button>
                </span>
              </Notice>
            </div>
          ) : null}
          {logoutError ? (
            <div style={{ marginBottom: 16 }}>
              <Notice tone="negative" icon="alert">
                {logoutError}
              </Notice>
            </div>
          ) : null}
          <SettingsSectionLabel hint="Profile and platform session. Password sign-in and sign-out controls are enforced by the backend; this screen does not bypass or weaken them.">
            Profile &amp; security
          </SettingsSectionLabel>
          <AccountSection user={user} onLogout={logout} />

          <SettingsSectionLabel hint="Broker trading access is separate from your platform login and from read-only market data.">
            Broker trading connection
          </SettingsSectionLabel>
          <BrokerSection />

          <SettingsSectionLabel hint="Read-only market-data access. The token value is encrypted at rest and never shown here.">
            Market data access
          </SettingsSectionLabel>
          <AnalyticsTokenSection />
        </>
      )}
    </div>
  );
}
