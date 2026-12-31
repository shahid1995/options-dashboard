"use client";
import { Suspense, useEffect, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { AuthProvider, useAuth } from "@/lib/useAuth";
import { sanitizeNextPath } from "@/lib/redirect";
import { loginUrl, getGoogleState } from "@/lib/api";
import { resolvePublicSenderOrigin } from "@/lib/senderOrigin";

const GOOGLE_CLIENT_ID = process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID || "";
import { C } from "@/lib/ui";

const INPUT_STYLE = {
  width: "100%",
  padding: "11px 13px",
  borderRadius: 8,
  border: `1px solid ${C.border}`,
  background: C.surface2,
  color: C.text,
  fontSize: 14,
  outline: "none",
  fontFamily: "inherit",
  boxSizing: "border-box",
};

const PRIMARY_BTN = {
  width: "100%",
  padding: "11px 20px",
  borderRadius: 8,
  border: "none",
  background: C.gold,
  color: "#0B0E14",
  fontSize: 14,
  fontWeight: 700,
  cursor: "pointer",
  fontFamily: "inherit",
};

const PAGE_STYLE = {
  minHeight: "100vh",
  display: "flex",
  alignItems: "center",
  justifyContent: "center",
  padding: "24px 16px",
  background: C.base,
  color: C.text,
  boxSizing: "border-box",
};

function LoginLoading({ message = "Checking your session…" }) {
  return (
    <div role="status" style={PAGE_STYLE}>
      <div style={{ fontSize: 13, color: C.muted }}>{message}</div>
    </div>
  );
}

function LoginPageContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const nextParam = searchParams?.get("next") || null;
  const reason = searchParams?.get("reason") || null;
  const safeNext = sanitizeNextPath(nextParam);
  const { isLoggedIn, loading, login, register, sessionError, clearAuthError, refresh } = useAuth();

  const [mode, setMode] = useState("signin");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [googleLoading, setGoogleLoading] = useState(false);
  const [googleError, setGoogleError] = useState("");
  const googleLockRef = useRef(false);
  const headingRef = useRef(null);

  useEffect(() => {
    if (!loading) headingRef.current?.focus?.();
  }, [loading]);

  useEffect(() => {
    if (!loading && isLoggedIn) {
      router.replace(safeNext);
    }
  }, [loading, isLoggedIn, router, safeNext]);

  if (loading) return <LoginLoading />;

  if (isLoggedIn) {
    return <LoginLoading message="Signing you in…" />;
  }

  const handleSubmit = async (event) => {
    event.preventDefault();
    setError("");
    setSuccess("");
    setSubmitting(true);
    clearAuthError?.();
    try {
      if (mode === "signup") {
        await register(email, password, displayName);
        await login(email, password);
        setSuccess("Account created. Signing you in…");
      } else {
        await login(email, password);
      }
    } catch (err) {
      setError(err?.message || (mode === "signup" ? "Registration failed." : "Invalid email or password."));
    } finally {
      setSubmitting(false);
    }
  };

  const resolveSenderOrigin = () => resolvePublicSenderOrigin();

  const handleGoogleLogin = async () => {
    // Synchronous lock to prevent duplicate clicks before state updates.
    if (googleLockRef.current || googleLoading || submitting) return;
    setError("");
    setSuccess("");
    setGoogleError("");
    clearAuthError?.();

    if (!GOOGLE_CLIENT_ID) {
      setGoogleError("Google Sign-In not configured.");
      return;
    }

    const senderOrigin = resolveSenderOrigin();
    if (!senderOrigin) {
      setGoogleError("Google Sign-In is not configured for this environment.");
      return;
    }

    // Acquire the synchronous lock only after validation succeeds.
    googleLockRef.current = true;
    setGoogleLoading(true);
    try {
      const { state, nonce } = await getGoogleState(safeNext);
      const redirectUri = senderOrigin;
      const params = new URLSearchParams({
        client_id: GOOGLE_CLIENT_ID,
        redirect_uri: redirectUri,
        response_type: "id_token",
        scope: "openid email profile",
        nonce: nonce,
        state: state,
        prompt: "select_account",
      });
      window.location.href = `https://accounts.google.com/o/oauth2/v2/auth?${params}`;
    } catch {
      googleLockRef.current = false;
      setGoogleError("Failed to initialize Google Sign-In. Please try again.");
      setGoogleLoading(false);
    }
  };

  const selectMode = (nextMode) => {
    setMode(nextMode);
    setError("");
    setSuccess("");
    clearAuthError?.();
  };

  return (
    <main style={PAGE_STYLE}>
      <div style={{ width: "100%", maxWidth: 420 }}>
        <div style={{ textAlign: "center", marginBottom: 22 }}>
          <div
            aria-hidden="true"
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
              marginBottom: 10,
            }}
          >
            SN
          </div>
          <div style={{ fontSize: 12, fontWeight: 800, letterSpacing: 1.4, color: C.muted }}>
            STRIKENOVA
          </div>
        </div>

        <div
          style={{
            background: C.surface,
            border: `1px solid ${C.border}`,
            borderRadius: 14,
            padding: "26px 22px",
          }}
        >
          <h1
            ref={headingRef}
            tabIndex={-1}
            style={{ fontSize: 20, fontWeight: 700, margin: "0 0 6px", textAlign: "center", outline: "none" }}
          >
            Sign in to StrikeNova
          </h1>
          <p style={{ fontSize: 13, color: C.muted, textAlign: "center", margin: "0 0 18px", lineHeight: 1.55 }}>
            Sign in to open your market workspace.
          </p>

          {reason === "expired" ? (
            <div
              role="status"
              data-testid="session-expired-notice"
              style={{
                marginBottom: 14,
                padding: "10px 12px",
                borderRadius: 8,
                border: `1px solid ${C.border}`,
                background: C.surface2,
                color: C.text,
                fontSize: 13,
                lineHeight: 1.5,
              }}
            >
              Your session has expired. Sign in again to continue.
            </div>
          ) : null}

          {sessionError ? (
            <div
              role="alert"
              data-testid="login-session-error"
              style={{
                marginBottom: 14,
                padding: "10px 12px",
                borderRadius: 8,
                border: `1px solid ${C.red}44`,
                background: "rgba(225,82,82,0.08)",
                color: C.red,
                fontSize: 13,
                lineHeight: 1.5,
              }}
            >
              <div style={{ marginBottom: 8 }}>Could not check your session: {sessionError}</div>
              <button
                type="button"
                onClick={refresh}
                style={{
                  fontSize: 12,
                  fontWeight: 700,
                  color: C.gold,
                  background: C.surface,
                  border: `1px solid ${C.border}`,
                  borderRadius: 6,
                  padding: "5px 12px",
                  cursor: "pointer",
                  fontFamily: "inherit",
                }}
              >
                Retry
              </button>
            </div>
          ) : null}

          <div
            role="tablist"
            aria-label="Authentication mode"
            style={{
              display: "flex",
              background: C.surface2,
              borderRadius: 8,
              padding: 3,
              marginBottom: 18,
              border: `1px solid ${C.border}`,
            }}
          >
            {[
              { key: "signin", label: "Sign In" },
              { key: "signup", label: "Create Account" },
            ].map((item) => (
              <button
                key={item.key}
                type="button"
                role="tab"
                aria-selected={mode === item.key}
                onClick={() => selectMode(item.key)}
                style={{
                  flex: 1,
                  fontSize: 12.5,
                  fontWeight: 700,
                  padding: "8px 0",
                  borderRadius: 6,
                  border: "none",
                  cursor: "pointer",
                  fontFamily: "inherit",
                  background: mode === item.key ? C.gold : "transparent",
                  color: mode === item.key ? "#0B0E14" : C.muted,
                }}
              >
                {item.label}
              </button>
            ))}
          </div>

          {error ? (
            <div
              role="alert"
              data-testid="login-error"
              style={{
                marginBottom: 14,
                padding: "10px 12px",
                borderRadius: 8,
                border: `1px solid ${C.red}44`,
                background: "rgba(225,82,82,0.08)",
                color: C.red,
                fontSize: 13,
                lineHeight: 1.5,
              }}
            >
              {error}
            </div>
          ) : null}

          {success ? (
            <div
              role="status"
              data-testid="login-success"
              style={{
                marginBottom: 14,
                padding: "10px 12px",
                borderRadius: 8,
                border: `1px solid ${C.green}44`,
                background: "rgba(76,175,125,0.08)",
                color: C.green,
                fontSize: 13,
              }}
            >
              {success}
            </div>
          ) : null}

          <div style={{ marginBottom: 16 }}>
            <button
              type="button"
              data-testid="login-google-btn"
              aria-label="Continue with Google"
              onClick={handleGoogleLogin}
              disabled={googleLoading || submitting}
              style={{
                ...PRIMARY_BTN,
                background: "transparent",
                color: C.text,
                border: `1px solid ${C.border}`,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                gap: 10,
                opacity: googleLoading || submitting ? 0.65 : 1,
                cursor: googleLoading || submitting ? "not-allowed" : "pointer",
              }}
            >
              <svg width="18" height="18" viewBox="0 0 48 48" aria-hidden="true">
                <path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/>
                <path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/>
                <path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"/>
                <path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/>
              </svg>
              {googleLoading ? "Redirecting…" : "Continue with Google"}
            </button>
            {googleError ? (
              <div
                role="alert"
                data-testid="login-google-error"
                style={{
                  marginTop: 8,
                  fontSize: 12.5,
                  color: C.red,
                  textAlign: "center",
                }}
              >
                {googleError}
              </div>
            ) : null}
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 10, margin: "0 0 16px", color: C.faint, fontSize: 11 }}>
            <span style={{ flex: 1, height: 1, background: C.border }} />
            or sign in with email
            <span style={{ flex: 1, height: 1, background: C.border }} />
          </div>

          <form onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
            {mode === "signup" ? (
              <div>
                <label htmlFor="login-display-name" style={{ display: "block", fontSize: 12, color: C.muted, marginBottom: 4 }}>
                  Display name
                </label>
                <input
                  id="login-display-name"
                  name="displayName"
                  type="text"
                  autoComplete="name"
                  value={displayName}
                  onChange={(event) => setDisplayName(event.target.value)}
                  style={INPUT_STYLE}
                />
              </div>
            ) : null}

            <div>
              <label htmlFor="login-email" style={{ display: "block", fontSize: 12, color: C.muted, marginBottom: 4 }}>
                Email
              </label>
              <input
                id="login-email"
                name="email"
                type="email"
                autoComplete="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                required
                style={INPUT_STYLE}
              />
            </div>

            <div>
              <label htmlFor="login-password" style={{ display: "block", fontSize: 12, color: C.muted, marginBottom: 4 }}>
                Password
              </label>
              <input
                id="login-password"
                name="password"
                type="password"
                autoComplete={mode === "signup" ? "new-password" : "current-password"}
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                required
                minLength={mode === "signup" ? 8 : undefined}
                style={INPUT_STYLE}
              />
            </div>

            <button
              type="submit"
              disabled={submitting}
              data-testid="login-submit"
              style={{ ...PRIMARY_BTN, opacity: submitting ? 0.65 : 1 }}
            >
              {submitting ? "Please wait…" : mode === "signup" ? "Create Account" : "Sign In"}
            </button>
          </form>

          <div style={{ display: "flex", alignItems: "center", gap: 10, margin: "18px 0", color: C.faint, fontSize: 11 }}>
            <span style={{ flex: 1, height: 1, background: C.border }} />
            or continue with
            <span style={{ flex: 1, height: 1, background: C.border }} />
          </div>

          <a
            href={loginUrl()}
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              gap: 8,
              width: "100%",
              padding: "11px 20px",
              borderRadius: 8,
              border: `1px solid ${C.border}`,
              color: C.text,
              fontSize: 13.5,
              fontWeight: 600,
              textDecoration: "none",
              boxSizing: "border-box",
            }}
          >
            Connect with Upstox
          </a>
        </div>

        <div style={{ textAlign: "center", marginTop: 16 }}>
          <a href="/" style={{ fontSize: 12.5, color: C.muted, textDecoration: "none" }}>
            Back to StrikeNova home
          </a>
        </div>
      </div>
    </main>
  );
}

// Next.js requires useSearchParams() to sit inside a Suspense boundary for the
// static prerender pass.
export default function LoginPage() {
  return (
    <AuthProvider>
      <Suspense fallback={<LoginLoading />}>
        <LoginPageContent />
      </Suspense>
    </AuthProvider>
  );
}
