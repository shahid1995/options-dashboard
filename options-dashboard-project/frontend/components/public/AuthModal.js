"use client";
import { useState, useEffect, useRef, useCallback } from "react";
import { C } from "@/lib/ui";
import {
  loginUrl,
  registerEmail,
  loginEmail,
  getGoogleState,
  resendVerification,
  requestClaim,
  forgotPassword,
  verifyMfa,
} from "@/lib/api";
import { safeRedirectPath } from "@/lib/session";
import { useRouter } from "next/navigation";

const INPUT_STYLE = {
  width: "100%",
  padding: "12px 14px",
  borderRadius: 8,
  border: `1px solid ${C.border}`,
  background: "rgba(11,14,20,0.6)",
  color: C.text,
  fontSize: 14,
  outline: "none",
  fontFamily: "inherit",
  boxSizing: "border-box",
};

const INPUT_FOCUS = { borderColor: C.gold };

const GOLD_BTN = {
  width: "100%",
  padding: "12px 24px",
  borderRadius: 8,
  border: "none",
  background: C.gold,
  color: "#0B0E14",
  fontSize: 14,
  fontWeight: 700,
  cursor: "pointer",
  fontFamily: "inherit",
  transition: "opacity 0.15s",
};

const GHOST_BTN = {
  width: "100%",
  padding: "12px 24px",
  borderRadius: 8,
  border: `1px solid ${C.border}`,
  background: "transparent",
  color: C.text,
  fontSize: 14,
  fontWeight: 600,
  cursor: "pointer",
  fontFamily: "inherit",
  transition: "border-color 0.15s, background 0.15s",
};

const GOOGLE_CLIENT_ID = process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID || "";

/**
 * Google Sign-In using OAuth redirect flow.
 * Redirects to Google's auth page — can never be blocked by popup blockers
 * or browser extensions. After sign-in, Google redirects back with an
 * id_token that we send to POST /auth/google.
 */
function GoogleSignInButton({ onError }) {
  const handleGoogleClick = () => {
    if (!GOOGLE_CLIENT_ID) {
      onError("Google Sign-In not configured.");
      return;
    }

    // Phase A security: Get HMAC-signed state from backend for nonce binding.
    // The backend generates a random nonce, embeds it in HMAC-signed state,
    // and returns the state string.  We include:
    //   - state: the HMAC-signed blob (returned to backend for validation)
    //   - nonce: a simple random value Google embeds in the ID token
    // On callback, we send both state and credential to the backend.
    // The backend validates the HMAC, extracts the expected nonce, and
    // compares it against the JWT nonce claim.
    getGoogleState()
      .then(({ state, nonce }) => {
        const redirectUri = window.location.origin;
        const params = new URLSearchParams({
          client_id: GOOGLE_CLIENT_ID,
          redirect_uri: redirectUri,
          response_type: "id_token",
          scope: "openid email profile",
          nonce: nonce, // Backend-generated nonce — will be in JWT and validated
          state: state, // HMAC-signed state — sent back for nonce binding
          prompt: "select_account",
        });
        window.location.href = `https://accounts.google.com/o/oauth2/v2/auth?${params}`;
      })
      .catch(() => {
        onError("Failed to initialize Google Sign-In. Please try again.");
      });
  };

  if (!GOOGLE_CLIENT_ID) {
    return (
      <div data-testid="auth-google-btn" style={{ marginBottom: 12 }}>
        <div style={{
          padding: "12px",
          textAlign: "center",
          border: `1px solid ${C.border}`,
          borderRadius: 8,
          color: C.faint,
          fontSize: 13,
        }}>
          Google Sign-In not configured
        </div>
      </div>
    );
  }

  return (
    <div data-testid="auth-google-btn" style={{ marginBottom: 12 }}>
      <button
        type="button"
        onClick={handleGoogleClick}
        style={{
          width: "100%",
          padding: "12px 24px",
          borderRadius: 8,
          border: `1px solid ${C.border}`,
          background: "transparent",
          color: C.text,
          fontSize: 14,
          fontWeight: 600,
          cursor: "pointer",
          fontFamily: "inherit",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          gap: 10,
          transition: "border-color 0.15s, background 0.15s",
        }}
        onMouseEnter={(e) => {
          e.currentTarget.style.borderColor = "#4285F4";
          e.currentTarget.style.background = "rgba(66,133,244,0.06)";
        }}
        onMouseLeave={(e) => {
          e.currentTarget.style.borderColor = C.border;
          e.currentTarget.style.background = "transparent";
        }}
      >
        <svg width="18" height="18" viewBox="0 0 48 48">
          <path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/>
          <path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/>
          <path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"/>
          <path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/>
        </svg>
        Continue with Google
      </button>
    </div>
  );
}

const AUTH_TABS = [
  { key: "signin", label: "Sign In" },
  { key: "signup", label: "Create Account" },
];

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not([disabled])",
  "input:not([disabled])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  '[tabindex]:not([tabindex="-1"])',
].join(",");

function getFocusable(container) {
  if (!container) return [];
  return Array.from(container.querySelectorAll(FOCUSABLE_SELECTOR)).filter(
    (el) =>
      el.getAttribute("tabindex") !== "-1" &&
      (el.offsetParent !== null || el === document.activeElement || !el.hidden)
  );
}

export default function AuthModal({ open, onClose, onAuth, mode = "signin", mfaChallenge = null }) {
  const router = useRouter();
  const [tab, setTab] = useState(mode === "signup" ? "signup" : "signin");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [mfaPanel, setMfaPanel] = useState(mfaChallenge || null);
  const [mfaCode, setMfaCode] = useState("");
  const [useRecoveryCode, setUseRecoveryCode] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const panelRef = useRef(null);
  const tabRefs = useRef([]);
  const previouslyFocusedRef = useRef(null);
  const modeRef = useRef(mode);
  modeRef.current = mode;
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  // Reset state on open/close and honour the requested entry intent.
  useEffect(() => {
    if (!open) return;
    setTab(mode === "signup" ? "signup" : "signin");
    setEmail("");
    setPassword("");
    setDisplayName("");
    setMfaPanel(mfaChallenge || null);
    setMfaCode("");
    setUseRecoveryCode(false);
    setError("");
    setSuccess("");
    setLoading(false);
  }, [open, mode, mfaChallenge]);

  // Initial focus, focus containment, Escape dismiss, and focus restoration.
  useEffect(() => {
    if (!open) return;
    previouslyFocusedRef.current =
      typeof document !== "undefined" ? document.activeElement : null;

    const panel = panelRef.current;
    const requestedTab = modeRef.current === "signup" ? "signup" : "signin";
    const initialTarget =
      panel?.querySelector(`#auth-modal-tab-${requestedTab}`) ||
      getFocusable(panel)[0] ||
      panel;
    initialTarget?.focus?.();

    const onKeyDown = (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onCloseRef.current?.();
        return;
      }
      if (e.key !== "Tab") return;
      const currentPanel = panelRef.current;
      const focusables = getFocusable(currentPanel);
      if (focusables.length === 0) {
        e.preventDefault();
        currentPanel?.focus?.();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (e.shiftKey) {
        if (active === first || !currentPanel.contains(active)) {
          e.preventDefault();
          last.focus();
        }
      } else if (active === last || !currentPanel.contains(active)) {
        e.preventDefault();
        first.focus();
      }
    };

    const onFocusIn = (e) => {
      const currentPanel = panelRef.current;
      if (!currentPanel || currentPanel.contains(e.target)) return;
      const first = getFocusable(currentPanel)[0] || currentPanel;
      first.focus?.();
    };

    document.addEventListener("keydown", onKeyDown);
    document.addEventListener("focusin", onFocusIn);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      document.removeEventListener("focusin", onFocusIn);
      const previous = previouslyFocusedRef.current;
      if (previous && typeof previous.focus === "function" && document.contains(previous)) {
        previous.focus();
      }
    };
  }, [open]);

  // Lock body scroll
  useEffect(() => {
    if (!open) return;
    const prev = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => { document.body.style.overflow = prev; };
  }, [open]);

  if (!open) return null;

  const selectTab = (nextTab) => {
    setTab(nextTab);
    setError("");
    setSuccess("");
  };

  const handleTabKeyDown = (event, index) => {
    let nextIndex = null;
    if (event.key === "ArrowRight" || event.key === "ArrowDown") {
      nextIndex = (index + 1) % AUTH_TABS.length;
    } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
      nextIndex = (index - 1 + AUTH_TABS.length) % AUTH_TABS.length;
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = AUTH_TABS.length - 1;
    }
    if (nextIndex === null) return;
    event.preventDefault();
    selectTab(AUTH_TABS[nextIndex].key);
    tabRefs.current[nextIndex]?.focus();
  };

  const handleAuthSuccess = (data, destination = "/dashboard") => {
    if (data?.mfa_required) {
      // F-07: password was valid but the account requires a second factor.
      setMfaPanel({ challengeToken: data.challenge_token, redirectPath: destination });
      setMfaCode("");
      setUseRecoveryCode(false);
      setError("");
      setSuccess("");
      setLoading(false);
      return;
    }
    // The backend delivers the session only in an HttpOnly cookie; never
    // place a session identifier in the URL or localStorage.
    setMfaPanel(null);
    setSuccess("Authenticated! Redirecting…");
    setLoading(false);
    setTimeout(() => {
      onClose();
      const appUrl = (process.env.NEXT_PUBLIC_APP_URL || "").replace(/\/$/, "");
      const target = safeRedirectPath(destination);
      if (appUrl) {
        window.location.assign(`${appUrl}${target}`);
      } else if (onAuth) {
        onAuth();
      } else {
        router.push(target);
      }
    }, 400);
  };

  const handleMfaSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setSuccess("");
    setLoading(true);
    const challengeToken = mfaPanel?.challengeToken;
    const redirectPath = mfaPanel?.redirectPath || "/dashboard";
    try {
      const trimmed = mfaCode.trim();
      const data = await verifyMfa(
        challengeToken,
        useRecoveryCode ? { recoveryCode: trimmed } : { code: trimmed }
      );
      setMfaCode("");
      handleAuthSuccess(data, redirectPath);
    } catch (err) {
      // Challenges are single-use: on failure the user must sign in again.
      setMfaPanel(null);
      setMfaCode("");
      setError(
        err.message || "Invalid authentication code. Please sign in again."
      );
      setLoading(false);
    }
  };

  const handleForgotPassword = async () => {
    const value = requireEmailForAction();
    if (!value) return;
    setError("");
    setSuccess("");
    setLoading(true);
    try {
      const data = await forgotPassword(value);
      setSuccess(
        data?.message ||
          "If this email belongs to an account, a password reset link has been sent."
      );
    } catch (err) {
      setError(err.message || "Could not request a password reset email.");
    } finally {
      setLoading(false);
    }
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setSuccess("");
    setLoading(true);
    try {
      if (tab === "signin") {
        const data = await loginEmail(email, password);
        handleAuthSuccess(data);
      } else {
        // F-01: registration never signs the user in and returns the same
        // generic message for new, duplicate, and existing accounts. The
        // account becomes usable only after the email is verified.
        const data = await registerEmail(email, password, displayName);
        setSuccess(
          data?.message ||
            "If this email can be registered, check your inbox to verify your account."
        );
        setPassword("");
        setLoading(false);
      }
    } catch (err) {
      setError(err.message || "Authentication failed. Please try again.");
      setLoading(false);
    }
  };

  const requireEmailForAction = () => {
    const value = email.trim();
    if (!value) {
      setError("Enter your email address first.");
      setSuccess("");
      return null;
    }
    return value;
  };

  const handleResendVerification = async () => {
    const value = requireEmailForAction();
    if (!value) return;
    setError("");
    setSuccess("");
    setLoading(true);
    try {
      const data = await resendVerification(value);
      setSuccess(
        data?.message || "If this account needs verification, a new email has been sent."
      );
    } catch (err) {
      setError(err.message || "Could not request a verification email.");
    } finally {
      setLoading(false);
    }
  };

  const handleRequestClaim = async () => {
    const value = requireEmailForAction();
    if (!value) return;
    setError("");
    setSuccess("");
    setLoading(true);
    try {
      const data = await requestClaim(value);
      setSuccess(
        data?.message || "If this account is eligible, a claim email has been sent."
      );
    } catch (err) {
      setError(err.message || "Could not request an account claim email.");
    } finally {
      setLoading(false);
    }
  };

  const handleBackdrop = (e) => {
    if (e.target === e.currentTarget) onClose();
  };

  return (
    <div
      data-testid="auth-modal-backdrop"
      onClick={handleBackdrop}
      role="dialog"
      aria-modal="true"
      aria-labelledby="auth-modal-title"
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 1000,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        background: "rgba(0,0,0,0.65)",
        backdropFilter: "blur(6px)",
        WebkitBackdropFilter: "blur(6px)",
        padding: 20,
      }}
    >
      <div
        ref={panelRef}
        data-testid="auth-modal-panel"
        onClick={(e) => e.stopPropagation()}
        style={{
          width: "100%",
          maxWidth: 400,
          background: C.surface,
          border: `1px solid ${C.border}`,
          borderRadius: 16,
          padding: "32px 28px 28px",
          position: "relative",
          boxShadow: "0 24px 60px rgba(0,0,0,0.5)",
          maxHeight: "90vh",
          overflowY: "auto",
        }}
      >
        {/* Close button */}
        <button
          type="button"
          data-testid="auth-modal-close"
          onClick={onClose}
          aria-label="Close"
          style={{
            position: "absolute",
            top: 14,
            right: 14,
            background: "none",
            border: "none",
            color: C.muted,
            fontSize: 20,
            cursor: "pointer",
            padding: "4px 8px",
            lineHeight: 1,
            borderRadius: 4,
          }}
        >
          ✕
        </button>

        {/* Header */}
        <div style={{ textAlign: "center", marginBottom: 24 }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "center", gap: 8, marginBottom: 4 }}>
            <span
              style={{
                width: 28,
                height: 28,
                borderRadius: 7,
                background: C.gold,
                color: "#0B0E14",
                display: "grid",
                placeItems: "center",
                fontWeight: 900,
                fontSize: 11,
              }}
            >
              SN
            </span>
            <span style={{ fontSize: 14, fontWeight: 800, letterSpacing: 1.2, color: C.text }}>
              STRIKENOVA
            </span>
          </div>
          <h2
            id="auth-modal-title"
            style={{ fontSize: 18, fontWeight: 700, color: C.text, margin: "8px 0 0" }}
          >
            {mfaPanel
              ? "Two-factor verification"
              : tab === "signin"
                ? "Welcome back"
                : "Create your account"}
          </h2>
        </div>

        {/* Tabs */}
        {!mfaPanel && (
        <div
          role="tablist"
          aria-label="Authentication mode"
          style={{ display: "flex", borderRadius: 8, border: `1px solid ${C.border}`, overflow: "hidden", marginBottom: 20 }}
        >
          {AUTH_TABS.map((t, index) => (
            <button
              key={t.key}
              ref={(el) => { tabRefs.current[index] = el; }}
              type="button"
              role="tab"
              id={`auth-modal-tab-${t.key}`}
              aria-selected={tab === t.key}
              aria-controls="auth-modal-panel"
              tabIndex={tab === t.key ? 0 : -1}
              data-testid={`auth-tab-${t.key}`}
              onClick={() => selectTab(t.key)}
              onKeyDown={(event) => handleTabKeyDown(event, index)}
              style={{
                flex: 1,
                padding: "9px 0",
                minHeight: 44,
                background: tab === t.key ? "rgba(201,161,90,0.12)" : "transparent",
                border: "none",
                borderBottom: tab === t.key ? `2px solid ${C.gold}` : "2px solid transparent",
                color: tab === t.key ? C.gold : C.muted,
                fontSize: 13,
                fontWeight: 600,
                cursor: "pointer",
                fontFamily: "inherit",
                transition: "color 0.15s, background 0.15s",
              }}
            >
              {t.label}
            </button>
          ))}
        </div>
        )}

        <div role="tabpanel" id="auth-modal-panel" aria-labelledby={`auth-modal-tab-${tab}`}>
        {/* Error */}
        {error && (
          <div
            data-testid="auth-error"
            style={{
              marginBottom: 14,
              padding: "10px 14px",
              borderRadius: 8,
              border: `1px solid ${C.red}`,
              background: "rgba(225,82,82,0.08)",
              color: C.red,
              fontSize: 13,
            }}
          >
            {error}
          </div>
        )}

        {/* Success */}
        {success && (
          <div
            data-testid="auth-success"
            style={{
              marginBottom: 14,
              padding: "10px 14px",
              borderRadius: 8,
              border: `1px solid ${C.green}`,
              background: "rgba(76,175,125,0.08)",
              color: C.green,
              fontSize: 13,
            }}
          >
            {success}
          </div>
        )}

        {/* F-07: second-factor verification (TOTP or single-use recovery code) */}
        {mfaPanel ? (
          <form onSubmit={handleMfaSubmit}>
            <p style={{ margin: "0 0 14px", fontSize: 13, color: C.muted, lineHeight: 1.5 }}>
              {useRecoveryCode
                ? "Enter one of your single-use recovery codes."
                : "Enter the 6-digit code from your authenticator app."}
            </p>
            <div style={{ marginBottom: 16 }}>
              <label
                htmlFor="auth-mfa-code"
                style={{ display: "block", fontSize: 12, color: C.muted, marginBottom: 4 }}
              >
                {useRecoveryCode ? "Recovery code" : "Authentication code"}
              </label>
              <input
                id="auth-mfa-code"
                data-testid="auth-mfa-code"
                type="text"
                inputMode={useRecoveryCode ? "text" : "numeric"}
                autoComplete="one-time-code"
                value={mfaCode}
                onChange={(e) => setMfaCode(e.target.value)}
                placeholder={useRecoveryCode ? "Recovery code" : "6-digit code"}
                required
                style={INPUT_STYLE}
                onFocus={(e) => { e.target.style.borderColor = C.gold; }}
                onBlur={(e) => { e.target.style.borderColor = C.border; }}
              />
            </div>
            <button
              type="submit"
              data-testid="auth-mfa-submit"
              disabled={loading}
              style={{ ...GOLD_BTN, opacity: loading ? 0.7 : 1 }}
            >
              {loading ? "Please wait…" : "Verify"}
            </button>
            <div style={{ marginTop: 12, textAlign: "center" }}>
              <button
                type="button"
                data-testid="auth-mfa-toggle-recovery"
                onClick={() => {
                  setUseRecoveryCode((prev) => !prev);
                  setMfaCode("");
                  setError("");
                }}
                disabled={loading}
                style={{
                  background: "none",
                  border: "none",
                  padding: 0,
                  color: C.gold,
                  fontSize: 12,
                  cursor: "pointer",
                  fontFamily: "inherit",
                  textDecoration: "underline",
                }}
              >
                {useRecoveryCode
                  ? "Use an authenticator code instead"
                  : "Use a recovery code instead"}
              </button>
            </div>
          </form>
        ) : (
        <>
        {/* Form */}
        <form onSubmit={handleSubmit}>
          {tab === "signup" && (
            <div style={{ marginBottom: 12 }}>
              <label htmlFor="auth-display-name" style={{ display: "block", fontSize: 12, color: C.muted, marginBottom: 4 }}>
                Display Name
              </label>
              <input
                id="auth-display-name"
                type="text"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder="Your name"
                required
                style={INPUT_STYLE}
                onFocus={(e) => { e.target.style.borderColor = C.gold; }}
                onBlur={(e) => { e.target.style.borderColor = C.border; }}
              />
            </div>
          )}

          <div style={{ marginBottom: 12 }}>
            <label htmlFor="auth-email" style={{ display: "block", fontSize: 12, color: C.muted, marginBottom: 4 }}>
              Email
            </label>
            <input
              id="auth-email"
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@example.com"
              required
              autoComplete="email"
              style={INPUT_STYLE}
              onFocus={(e) => { e.target.style.borderColor = C.gold; }}
              onBlur={(e) => { e.target.style.borderColor = C.border; }}
            />
          </div>

          <div style={{ marginBottom: 18 }}>
            <label htmlFor="auth-password" style={{ display: "block", fontSize: 12, color: C.muted, marginBottom: 4 }}>
              Password
            </label>
            <input
              id="auth-password"
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={tab === "signin" ? "Enter your password" : "Min. 15 characters"}
              required
              minLength={tab === "signup" ? 15 : undefined}
              autoComplete={tab === "signin" ? "current-password" : "new-password"}
              style={INPUT_STYLE}
              onFocus={(e) => { e.target.style.borderColor = C.gold; }}
              onBlur={(e) => { e.target.style.borderColor = C.border; }}
            />
          </div>

          <button
            type="submit"
            data-testid="auth-submit"
            disabled={loading}
            style={{ ...GOLD_BTN, opacity: loading ? 0.7 : 1 }}
          >
            {loading ? "Please wait…" : tab === "signin" ? "Sign In" : "Create Account"}
          </button>

          {/* F-01: resend verification and legacy account owner-claim */}
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              gap: 12,
              marginTop: 12,
              flexWrap: "wrap",
            }}
          >
            <button
              type="button"
              data-testid="auth-resend-verification"
              onClick={handleResendVerification}
              disabled={loading}
              style={{
                background: "none",
                border: "none",
                padding: 0,
                color: C.gold,
                fontSize: 12,
                cursor: "pointer",
                fontFamily: "inherit",
                textDecoration: "underline",
              }}
            >
              Resend verification email
            </button>
            <button
              type="button"
              data-testid="auth-request-claim"
              onClick={handleRequestClaim}
              disabled={loading}
              style={{
                background: "none",
                border: "none",
                padding: 0,
                color: C.muted,
                fontSize: 12,
                cursor: "pointer",
                fontFamily: "inherit",
                textDecoration: "underline",
              }}
            >
              Claim an existing account
            </button>
            {tab === "signin" && (
              <button
                type="button"
                data-testid="auth-forgot-password"
                onClick={handleForgotPassword}
                disabled={loading}
                style={{
                  background: "none",
                  border: "none",
                  padding: 0,
                  color: C.muted,
                  fontSize: 12,
                  cursor: "pointer",
                  fontFamily: "inherit",
                  textDecoration: "underline",
                }}
              >
                Forgot password?
              </button>
            )}
          </div>
        </form>

        {/* Divider */}
        <div style={{ display: "flex", alignItems: "center", gap: 12, margin: "20px 0" }}>
          <div style={{ flex: 1, height: 1, background: C.border }} />
          <span style={{ fontSize: 12, color: C.faint, whiteSpace: "nowrap" }}>or continue with</span>
          <div style={{ flex: 1, height: 1, background: C.border }} />
        </div>

        {/* Google Sign-In (redirect flow; the callback handler on public
            pages completes cookie-only sign-in or surfaces an MFA challenge) */}
        <GoogleSignInButton onError={(msg) => setError(msg)} />

        {/* Upstox OAuth */}
        <a
          href={loginUrl()}
          data-testid="auth-upstox-btn"
          style={{
            ...GHOST_BTN,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: 8,
            textDecoration: "none",
          }}
          onMouseEnter={(e) => { e.currentTarget.style.borderColor = C.gold; e.currentTarget.style.background = "rgba(201,161,90,0.06)"; }}
          onMouseLeave={(e) => { e.currentTarget.style.borderColor = C.border; e.currentTarget.style.background = "transparent"; }}
        >
          <span style={{ fontWeight: 800, color: "#4FACFE", fontSize: 15 }}>&#8593;</span>
          Connect with Upstox
        </a>
        </>
        )}

        {/* Footer note — verified against backend account_security.py and crypto.py */}
        <div
          data-testid="auth-security-note"
          style={{ marginTop: 20, textAlign: "center", fontSize: 11, color: C.faint, lineHeight: 1.5 }}
        >
          Passwords are stored as salted scrypt hashes; legacy PBKDF2-HMAC-SHA256 hashes are
          upgraded on sign-in.
          <br />
          Broker credentials and tokens are encrypted at rest with server-side keys.
        </div>
        </div>
      </div>
    </div>
  );
}
