"use client";
import { useState, useEffect, useCallback } from "react";
import { C } from "@/lib/ui";
import { useAuth } from "@/lib/useAuth";
import {
  loginUrl,
  connectBroker,
  startBrokerConnect,
  connectAnalyticsToken,
  getAnalyticsTokenStatus,
  removeAnalyticsToken,
  getGoogleState,
  resendVerification,
  requestClaim,
  stepUp,
  getMfaStatus,
  enrollMfa,
  enableMfa,
  disableMfa,
  regenerateRecoveryCodes,
} from "@/lib/api";
import {
  consumeGoogleLinkResult,
  setGoogleLinkIntent,
  setPendingMfaChallenge,
  MFA_REQUIRED_EVENT,
} from "@/lib/session";

const GOOGLE_CLIENT_ID = process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID || "";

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

// ─── Step-up re-authentication (Priority D) ────────────────────────────────

/**
 * Sensitive actions (MFA changes, broker credentials/reconnection, analytics
 * token changes) require a fresh, single-use step-up proof bound to the
 * current user, session and purpose. The proof is fetched immediately before
 * the action, kept only in memory, sent as the X-Step-Up-Token header, and
 * never placed in a URL or browser storage.
 */
function useStepUp() {
  const [request, setRequest] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  const beginStepUp = (purpose, title, action, options = {}) => {
    setError(null);
    setRequest({
      purpose,
      title,
      action,
      requiresSecondFactor: !!options.requiresSecondFactor,
      onSettled: options.onSettled,
    });
  };

  const cancelStepUp = () => {
    if (busy) return;
    const pending = request;
    setRequest(null);
    setError(null);
    pending?.onSettled?.();
  };

  const confirmStepUp = async (credentials) => {
    if (!request) return;
    const pending = request;
    setBusy(true);
    setError(null);
    try {
      const data = await stepUp(pending.purpose, credentials);
      const token = data?.step_up_token;
      if (!token) throw new Error("Confirmation failed");
      await pending.action(token);
      setRequest(null);
    } catch (err) {
      pending?.onSettled?.();
      setError(err?.response?.data?.detail || err?.message || "Confirmation failed");
    } finally {
      setBusy(false);
    }
  };

  return {
    request,
    busy,
    error,
    beginStepUp,
    cancelStepUp,
    confirmStepUp,
  };
}

function StepUpPanel({ step }) {
  const [password, setPassword] = useState("");
  const [factor, setFactor] = useState("totp");
  const [code, setCode] = useState("");
  const [recoveryCode, setRecoveryCode] = useState("");
  useEffect(() => {
    if (!step.request) {
      setPassword("");
      setFactor("totp");
      setCode("");
      setRecoveryCode("");
    }
  }, [step.request]);
  if (!step.request) return null;

  const handleSubmit = (e) => {
    e.preventDefault();
    const credentials = { password };
    if (step.request.requiresSecondFactor) {
      if (factor === "recovery") credentials.recoveryCode = recoveryCode;
      else credentials.code = code;
    }
    step.confirmStepUp(credentials);
  };

  return (
    <div style={{ ...card, border: `1px solid ${C.gold}66` }} data-testid="step-up-panel">
      <div style={{ ...sectionTitle, marginBottom: 8 }}>Confirm Your Identity</div>
      <div style={{ fontSize: 12, color: C.muted, marginBottom: 10, lineHeight: 1.5 }}>
        {step.request.title}
      </div>
      <form onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <input
          type="password"
          placeholder="Current password"
          aria-label="Current password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          required
          autoComplete="current-password"
          style={inputBase}
        />
        {step.request.requiresSecondFactor && (
          <>
            <div style={{ display: "flex", gap: 8 }}>
              <button
                type="button"
                onClick={() => setFactor("totp")}
                style={{ ...btnOutline, flex: 1, opacity: factor === "totp" ? 1 : 0.55 }}
              >
                Authenticator code
              </button>
              <button
                type="button"
                onClick={() => setFactor("recovery")}
                style={{ ...btnOutline, flex: 1, opacity: factor === "recovery" ? 1 : 0.55 }}
              >
                Recovery code
              </button>
            </div>
            {factor === "totp" ? (
              <input
                type="text"
                inputMode="numeric"
                placeholder="6-digit authenticator code"
                aria-label="Authenticator code"
                value={code}
                onChange={(e) => setCode(e.target.value)}
                required
                autoComplete="one-time-code"
                style={inputBase}
              />
            ) : (
              <input
                type="text"
                placeholder="Recovery code"
                aria-label="Recovery code"
                value={recoveryCode}
                onChange={(e) => setRecoveryCode(e.target.value)}
                required
                autoComplete="off"
                style={inputBase}
              />
            )}
          </>
        )}
        <FlashMessage text={step.error} isError />
        <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
          <button
            type="submit"
            disabled={step.busy}
            style={{ ...btnPrimary, flex: "1 1 140px", opacity: step.busy ? 0.6 : 1 }}
          >
            {step.busy ? "Verifying…" : "Confirm"}
          </button>
          <button
            type="button"
            onClick={step.cancelStepUp}
            disabled={step.busy}
            style={{ ...btnOutline, flex: "1 1 100px" }}
          >
            Cancel
          </button>
        </div>
        <div style={{ fontSize: 9, color: C.faint, letterSpacing: 0.4 }}>
          SINGLE-USE CONFIRMATION · VALID UP TO 5 MINUTES · NOT STORED OR PLACED IN URLS
        </div>
      </form>
    </div>
  );
}

// ─── Auth form (logged out) ────────────────────────────────────────────────

function AuthForm({ authLogin, authRegister }) {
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
        const result = await authRegister(email, password, displayName);
        // F-01: registration is non-committal until the email is verified.
        setMessage(
          result?.message ||
            "If this email can be registered, check your inbox to verify your account."
        );
        setIsError(false);
        setMode("login");
        setPassword("");
      } else {
        const result = await authLogin(email, password);
        if (result?.mfa_required) {
          setPendingMfaChallenge({
            challengeToken: result.challenge_token,
            redirectPath: "/dashboard",
          });
          if (typeof window !== "undefined") {
            window.dispatchEvent(new Event(MFA_REQUIRED_EVENT));
          }
          return;
        }
      }
    } catch (err) {
      setMessage(err.message);
      setIsError(true);
    } finally {
      setLoading(false);
    }
  };

  const handleResend = async () => {
    setMessage(null);
    setIsError(false);
    if (!email.trim()) {
      setMessage("Enter your email address first.");
      setIsError(true);
      return;
    }
    try {
      const data = await resendVerification(email.trim());
      setMessage(
        data?.message || "If this account needs verification, a new email has been sent."
      );
    } catch (err) {
      setMessage(err.message || "Could not request a verification email.");
      setIsError(true);
    }
  };

  const handleClaim = async () => {
    setMessage(null);
    setIsError(false);
    if (!email.trim()) {
      setMessage("Enter your email address first.");
      setIsError(true);
      return;
    }
    try {
      const data = await requestClaim(email.trim());
      setMessage(
        data?.message || "If this account is eligible, a claim email has been sent."
      );
    } catch (err) {
      setMessage(err.message || "Could not request an account claim email.");
      setIsError(true);
    }
  };

  const toggleMode = () => {
    setMode((m) => (m === "login" ? "register" : "login"));
    setMessage(null);
    setIsError(false);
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
            placeholder={mode === "register" ? "Min. 15 characters" : "Password"}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            minLength={mode === "register" ? 15 : undefined}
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
            {loading ? "Working…" : mode === "login" ? "Sign In" : "Create Account"}
          </button>

          {mode === "login" && (
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                gap: 12,
                flexWrap: "wrap",
              }}
            >
              <button
                type="button"
                data-testid="settings-resend-verification"
                onClick={handleResend}
                disabled={loading}
                style={{
                  background: "none",
                  border: "none",
                  padding: 0,
                  color: C.gold,
                  fontSize: 11,
                  cursor: "pointer",
                  fontFamily: "inherit",
                  textDecoration: "underline",
                }}
              >
                Resend verification email
              </button>
              <button
                type="button"
                data-testid="settings-request-claim"
                onClick={handleClaim}
                disabled={loading}
                style={{
                  background: "none",
                  border: "none",
                  padding: 0,
                  color: C.muted,
                  fontSize: 11,
                  cursor: "pointer",
                  fontFamily: "inherit",
                  textDecoration: "underline",
                }}
              >
                Claim an existing account
              </button>
            </div>
          )}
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

function AccountSection({ user, onLogout }) {
  const [linkMessage, setLinkMessage] = useState(null);
  const [linkIsError, setLinkIsError] = useState(false);

  useEffect(() => {
    const result = consumeGoogleLinkResult();
    if (result?.message) {
      setLinkMessage(result.message);
      setLinkIsError(!result.success);
    }
  }, []);

  const handleLinkGoogle = async () => {
    setLinkMessage(null);
    setLinkIsError(false);
    if (!GOOGLE_CLIENT_ID) {
      setLinkMessage("Google Sign-In not configured.");
      setLinkIsError(true);
      return;
    }
    try {
      const { state, nonce } = await getGoogleState();
      setGoogleLinkIntent("/settings");
      const params = new URLSearchParams({
        client_id: GOOGLE_CLIENT_ID,
        redirect_uri: window.location.origin,
        response_type: "id_token",
        scope: "openid email profile",
        nonce,
        state,
        prompt: "select_account",
      });
      window.location.href = `https://accounts.google.com/o/oauth2/v2/auth?${params}`;
    } catch (err) {
      setLinkMessage(
        err.message || "Failed to initialize Google account linking. Please try again."
      );
      setLinkIsError(true);
    }
  };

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

      {linkMessage && (
        <div style={{ marginBottom: 12 }}>
          <FlashMessage text={linkMessage} isError={linkIsError} />
        </div>
      )}

      {user.identity_source !== "google" && (
        <div style={{ marginBottom: 12 }}>
          <button
            type="button"
            data-testid="account-link-google"
            onClick={handleLinkGoogle}
            style={btnOutline}
          >
            Link Google account
          </button>
          <div style={{ fontSize: 10, color: C.faint, marginTop: 6, lineHeight: 1.4 }}>
            Requires a verified account and a Google account with the same email.
            You will be asked to sign in with Google, then returned here.
          </div>
        </div>
      )}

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

// ─── Two-factor authentication section (Priorities B, C, D) ────────────────

function MfaSection({ mfaEnabled, onChange }) {
  const step = useStepUp();
  const [enrollment, setEnrollment] = useState(null);
  const [code, setCode] = useState("");
  const [recoveryCodes, setRecoveryCodes] = useState(null);
  const [message, setMessage] = useState(null);
  const [isError, setIsError] = useState(false);

  const resetMessages = () => {
    setMessage(null);
    setIsError(false);
  };

  const startEnrollment = () => {
    resetMessages();
    setRecoveryCodes(null);
    step.beginStepUp(
      "mfa_enroll",
      "Confirm your identity to begin authenticator setup.",
      async (token) => {
        const result = await enrollMfa(token);
        setEnrollment({ secret: result.secret, otpauth_uri: result.otpauth_uri });
        setCode("");
      },
      { requiresSecondFactor: mfaEnabled }
    );
  };

  const handleEnable = (e) => {
    e.preventDefault();
    resetMessages();
    const normalized = code.trim();
    if (!normalized) {
      setMessage("Enter the 6-digit code from your authenticator app.");
      setIsError(true);
      return;
    }
    step.beginStepUp(
      "mfa_enable",
      "Confirm your identity to enable two-factor authentication.",
      async (token) => {
        const result = await enableMfa(normalized, token);
        setRecoveryCodes(result.recovery_codes || []);
        setEnrollment(null);
        setCode("");
        onChange(true);
        setMessage("Two-factor authentication is enabled.");
      },
      { requiresSecondFactor: mfaEnabled }
    );
  };

  const handleRegenerate = () => {
    resetMessages();
    setEnrollment(null);
    step.beginStepUp(
      "mfa_recovery_regenerate",
      "Confirm your identity to regenerate recovery codes. Existing codes will stop working.",
      async (token) => {
        const result = await regenerateRecoveryCodes(token);
        setRecoveryCodes(result.recovery_codes || []);
        setMessage("Recovery codes regenerated. Previous codes are no longer valid.");
      },
      { requiresSecondFactor: true }
    );
  };

  const handleDisable = () => {
    resetMessages();
    setEnrollment(null);
    step.beginStepUp(
      "mfa_disable",
      "Disabling two-factor authentication requires both your password and a second factor.",
      async (token) => {
        await disableMfa({}, token);
        onChange(false);
        setRecoveryCodes(null);
        setMessage("Two-factor authentication is disabled.");
      },
      { requiresSecondFactor: true }
    );
  };

  return (
    <div style={card}>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          marginBottom: 14,
        }}
      >
        <div style={sectionTitle}>Two-Factor Authentication</div>
        <StatusChip active={mfaEnabled} label={mfaEnabled ? "ENABLED" : "DISABLED"} />
      </div>

      {recoveryCodes && (
        <div
          style={{
            background: C.surface2,
            border: `1px solid ${C.gold}55`,
            borderRadius: 10,
            padding: 14,
            marginBottom: 12,
          }}
        >
          <div style={{ fontSize: 12, fontWeight: 700, color: C.text, marginBottom: 6 }}>
            Save these recovery codes now
          </div>
          <div style={{ fontSize: 11, color: C.muted, marginBottom: 8, lineHeight: 1.5 }}>
            Each code can be used once. They will not be shown again.
          </div>
          <div
            data-testid="recovery-codes"
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fit, minmax(120px, 1fr))",
              gap: 6,
              marginBottom: 10,
            }}
          >
            {recoveryCodes.map((rc) => (
              <code
                key={rc}
                style={{
                  fontSize: 12,
                  color: C.gold,
                  background: "rgba(0,0,0,0.25)",
                  borderRadius: 6,
                  padding: "6px 8px",
                  textAlign: "center",
                  letterSpacing: 0.5,
                }}
              >
                {rc}
              </code>
            ))}
          </div>
          <button
            type="button"
            onClick={() => setRecoveryCodes(null)}
            style={btnOutline}
          >
            I have saved these codes
          </button>
        </div>
      )}

      {!mfaEnabled && enrollment && (
        <form onSubmit={handleEnable} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <div style={{ fontSize: 12, color: C.muted, lineHeight: 1.5 }}>
            Add this secret to your authenticator app, then enter the 6-digit code it shows.
          </div>
          <div style={{ fontSize: 11, color: C.faint, letterSpacing: 0.4 }}>
            MANUAL SETUP KEY
          </div>
          <code
            data-testid="totp-secret"
            style={{
              fontSize: 12,
              color: C.gold,
              background: C.surface2,
              border: `1px solid ${C.border}`,
              borderRadius: 8,
              padding: "10px 12px",
              wordBreak: "break-all",
            }}
          >
            {enrollment.secret}
          </code>
          {enrollment.otpauth_uri && (
            <div style={{ fontSize: 10, color: C.faint, wordBreak: "break-all", lineHeight: 1.4 }}>
              {enrollment.otpauth_uri}
            </div>
          )}
          <input
            type="text"
            inputMode="numeric"
            placeholder="6-digit code"
            aria-label="Authenticator code"
            value={code}
            onChange={(e) => setCode(e.target.value)}
            required
            autoComplete="one-time-code"
            style={inputBase}
          />
          <button
            type="submit"
            disabled={step.busy}
            style={{ ...btnPrimary, opacity: step.busy ? 0.6 : 1 }}
          >
            {step.busy ? "Verifying…" : "Verify & Enable"}
          </button>
          <button
            type="button"
            onClick={() => {
              setEnrollment(null);
              setCode("");
            }}
            disabled={step.busy}
            style={btnOutline}
          >
            Cancel setup
          </button>
        </form>
      )}

      {(!mfaEnabled ? !enrollment : true) && (
        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          {!mfaEnabled ? (
            <>
              <div style={{ fontSize: 12, color: C.muted, lineHeight: 1.5 }}>
                Protect your account with an authenticator app and single-use recovery codes.
              </div>
              <button
                type="button"
                onClick={startEnrollment}
                disabled={step.busy}
                style={{ ...btnPrimary, opacity: step.busy ? 0.6 : 1 }}
              >
                Set Up Authenticator
              </button>
            </>
          ) : (
            <>
              <div style={{ fontSize: 12, color: C.muted, lineHeight: 1.5 }}>
                Two-factor authentication is active. Sensitive actions require your password and a second factor.
              </div>
              <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
                <button
                  type="button"
                  onClick={handleRegenerate}
                  disabled={step.busy}
                  style={{ ...btnOutline, flex: "1 1 180px" }}
                >
                  Regenerate Recovery Codes
                </button>
                <button
                  type="button"
                  onClick={handleDisable}
                  disabled={step.busy}
                  style={{ ...btnDanger, flex: "1 1 140px", padding: "10px 20px" }}
                >
                  Disable MFA
                </button>
              </div>
            </>
          )}
        </div>
      )}

      <div style={{ marginTop: 10 }}>
        <FlashMessage text={message} isError={isError} />
      </div>
      <div style={{ marginTop: 10 }}>
        <StepUpPanel step={step} />
      </div>

      <div style={{ fontSize: 9, color: C.faint, letterSpacing: 0.4, marginTop: 10 }}>
        TOTP · SINGLE-USE RECOVERY CODES · STEP-UP PROTECTED
      </div>
    </div>
  );
}

// ─── Broker connection section ─────────────────────────────────────────────

function BrokerSection({ mfaEnabled }) {
  const step = useStepUp();
  const [apiKey, setApiKey] = useState("");
  const [apiSecret, setApiSecret] = useState("");
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState(null);
  const [isError, setIsError] = useState(false);

  const handleConnect = (e) => {
    e.preventDefault();
    setLoading(true);
    setMessage(null);
    setIsError(false);
    step.beginStepUp(
      "broker_credentials",
      "Confirm your identity to store or replace your broker API credentials.",
      async (token) => {
        try {
          const result = await connectBroker(
            "UPSTOX",
            apiKey,
            apiSecret,
            undefined,
            undefined,
            token
          );
          setMessage(`Credentials stored. Status: ${result.status}`);
          setApiKey("");
          setApiSecret("");
        } catch (err) {
          setMessage(
            err?.response?.data?.detail || err.message || "Failed to store credentials"
          );
          setIsError(true);
        } finally {
          setLoading(false);
        }
      },
      {
        requiresSecondFactor: mfaEnabled,
        onSettled: () => setLoading(false),
      }
    );
  };

  const handleOAuthConnect = () => {
    setLoading(true);
    setMessage(null);
    setIsError(false);
    step.beginStepUp(
      "broker_reconnect",
      "Confirm your identity to connect your broker account via OAuth.",
      async (token) => {
        try {
          const result = await startBrokerConnect("UPSTOX", undefined, token);
          if (result?.authorization_url) {
            window.location.assign(result.authorization_url);
          } else {
            throw new Error("Failed to start broker authorization");
          }
        } catch (err) {
          setMessage(
            err?.response?.data?.detail || err.message || "Failed to start broker authorization"
          );
          setIsError(true);
          setLoading(false);
        }
      },
      {
        requiresSecondFactor: mfaEnabled,
        onSettled: () => setLoading(false),
      }
    );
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
        <StatusChip active={false} label="NOT CONNECTED" />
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
          <button
            type="button"
            onClick={handleOAuthConnect}
            disabled={loading}
            style={{ ...btnOutline, flex: "1 1 160px", opacity: loading ? 0.6 : 1 }}
          >
            Connect via OAuth →
          </button>
        </div>
      </form>

      <div style={{ marginTop: 10 }}>
        <StepUpPanel step={step} />
      </div>

      <div style={{ fontSize: 9, color: C.faint, letterSpacing: 0.4, marginTop: 10 }}>
        CREDENTIALS ENCRYPTED AT REST · NEVER LOGGED OR EXPOSED · BYOB ARCHITECTURE
      </div>
    </div>
  );
}

// ─── Analytics Token section ───────────────────────────────────────────────

function AnalyticsTokenSection({ mfaEnabled }) {
  const step = useStepUp();
  const [hasToken, setHasToken] = useState(null);
  const [tokenInput, setTokenInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState(null);
  const [isError, setIsError] = useState(false);

  const checkStatus = useCallback(async () => {
    try {
      const result = await getAnalyticsTokenStatus();
      setHasToken(result.has_analytics_token);
    } catch {
      setHasToken(null);
    }
  }, []);

  useEffect(() => {
    checkStatus();
  }, [checkStatus]);

  const handleStore = (e) => {
    e.preventDefault();
    setLoading(true);
    setMessage(null);
    setIsError(false);
    step.beginStepUp(
      "analytics_token",
      "Confirm your identity to store or replace your Analytics Token.",
      async (token) => {
        try {
          await connectAnalyticsToken(tokenInput, "UPSTOX", token);
          setMessage("Analytics Token stored successfully.");
          setTokenInput("");
          checkStatus();
        } catch (err) {
          setMessage(err?.response?.data?.detail || err.message || "Failed to store token");
          setIsError(true);
        } finally {
          setLoading(false);
        }
      },
      {
        requiresSecondFactor: mfaEnabled,
        onSettled: () => setLoading(false),
      }
    );
  };

  const handleRemove = () => {
    setLoading(true);
    setMessage(null);
    setIsError(false);
    step.beginStepUp(
      "analytics_token",
      "Confirm your identity to remove your Analytics Token.",
      async (token) => {
        try {
          await removeAnalyticsToken("UPSTOX", token);
          setMessage("Analytics Token removed.");
          checkStatus();
        } catch (err) {
          setMessage(err?.response?.data?.detail || err.message || "Failed to remove token");
          setIsError(true);
        } finally {
          setLoading(false);
        }
      },
      {
        requiresSecondFactor: mfaEnabled,
        onSettled: () => setLoading(false),
      }
    );
  };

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
          active={hasToken === true}
          label={
            hasToken === null
              ? "CHECKING…"
              : hasToken
                ? "CONNECTED"
                : "NOT CONNECTED"
          }
        />
      </div>

      {hasToken ? (
        <div>
          <div style={{ fontSize: 12, color: C.muted, marginBottom: 12, lineHeight: 1.5 }}>
            Your Upstox Analytics Token is stored and will be used for background GEX data capture.
          </div>
          <button onClick={handleRemove} disabled={loading} style={{ ...btnDanger, opacity: loading ? 0.6 : 1 }}>
            {loading ? "Removing…" : "Remove Analytics Token"}
          </button>
        </div>
      ) : (
        <form onSubmit={handleStore} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <div style={{ fontSize: 12, color: C.muted, marginBottom: 2, lineHeight: 1.5 }}>
            Store your Upstox Analytics Token for read-only market data access (1-year validity).
          </div>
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
            {loading ? "Storing…" : "Store Analytics Token"}
          </button>
        </form>
      )}

      {message && hasToken && (
        <div style={{ marginTop: 10 }}>
          <FlashMessage text={message} isError={isError} />
        </div>
      )}

      <div style={{ marginTop: 10 }}>
        <StepUpPanel step={step} />
      </div>

      <div style={{ fontSize: 9, color: C.faint, letterSpacing: 0.4, marginTop: 10 }}>
        READ-ONLY · 1-YEAR VALIDITY · ENCRYPTED AT REST · NEVER EXPOSED IN UI/LOGS
      </div>
    </div>
  );
}

// ─── Main Settings page ────────────────────────────────────────────────────

export default function SettingsPage() {
  const { user, loading, isLoggedIn, login, register, logout } = useAuth();
  // null means the MFA status has not loaded or could not be determined; the
  // UI then treats second-factor confirmation as required conservatively.
  const [mfaEnabled, setMfaEnabled] = useState(null);
  const [mfaStatusError, setMfaStatusError] = useState(false);

  useEffect(() => {
    if (!isLoggedIn) {
      setMfaEnabled(null);
      setMfaStatusError(false);
      return;
    }
    let active = true;
    setMfaStatusError(false);
    getMfaStatus()
      .then((result) => {
        if (active) setMfaEnabled(!!result?.enabled);
      })
      .catch(() => {
        if (active) {
          setMfaEnabled(null);
          setMfaStatusError(true);
        }
      });
    return () => {
      active = false;
    };
  }, [isLoggedIn, user?.user_id]);

  if (loading) {
    return (
      <div style={{ maxWidth: 700 }}>
        <div style={{ textAlign: "center", padding: "60px 20px", color: C.muted, fontSize: 13 }}>
          Checking authentication…
        </div>
      </div>
    );
  }

  return (
    <div style={{ maxWidth: 700 }}>
      {!isLoggedIn ? (
        <AuthForm authLogin={login} authRegister={register} />
      ) : (
        <>
          <AccountSection user={user} onLogout={logout} />
          {mfaStatusError && (
            <div style={card}>
              <FlashMessage
                text="Could not load your MFA status. Sensitive actions will still require second-factor confirmation; reload the page to manage MFA."
                isError
              />
            </div>
          )}
          <MfaSection mfaEnabled={mfaEnabled === true} onChange={setMfaEnabled} />
          <BrokerSection mfaEnabled={mfaEnabled !== false} />
          <AnalyticsTokenSection mfaEnabled={mfaEnabled !== false} />
        </>
      )}
    </div>
  );
}
