"use client";
import { Suspense, useEffect, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { AuthProvider, useAuth } from "@/lib/useAuth";
import { sanitizeNextPath } from "@/lib/redirect";
import { loginUrl } from "@/lib/api";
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
