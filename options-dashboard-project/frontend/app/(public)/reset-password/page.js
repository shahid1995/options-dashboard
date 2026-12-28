"use client";
import { useEffect, useRef, useState } from "react";
import { C } from "@/lib/ui";
import { resetPassword } from "@/lib/api";
import { captureActionTokenFromUrl } from "@/lib/session";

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

/**
 * F-06: Password reset page.
 *
 * The reset email links to /reset-password#token=... . The token is
 * single-use, expiring, and scrubbed from the URL before the request is sent.
 * Setting a new password revokes every existing session.
 */
export default function ResetPasswordPage() {
  const [token, setToken] = useState(null);
  const [status, setStatus] = useState("checking");
  const [message, setMessage] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [loading, setLoading] = useState(false);
  const capturedRef = useRef(false);

  useEffect(() => {
    if (capturedRef.current) return;
    capturedRef.current = true;

    const captured = captureActionTokenFromUrl();
    if (!captured?.token || captured.action !== "reset") {
      setStatus("error");
      setMessage(
        "This password reset link is missing or invalid. Request a new reset email and try again."
      );
      return;
    }
    setToken(captured.token);
    setStatus("ready");
  }, []);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setMessage("");
    if (password.length < 15) {
      setStatus("error");
      setMessage("Password must be at least 15 characters.");
      return;
    }
    if (password !== confirmPassword) {
      setStatus("error");
      setMessage("Passwords do not match.");
      return;
    }
    setLoading(true);
    try {
      const data = await resetPassword(token, password);
      setPassword("");
      setConfirmPassword("");
      setStatus("success");
      setMessage(
        data?.message || "Password reset complete. Sign in with your new password."
      );
    } catch (err) {
      setStatus("error");
      setMessage(err?.message || "Invalid or expired password reset token.");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      style={{
        maxWidth: 440,
        margin: "0 auto",
        padding: "64px 20px",
        display: "flex",
        flexDirection: "column",
        gap: 20,
      }}
    >
      <h1 style={{ fontSize: 24, fontWeight: 800, color: C.text, margin: 0 }}>
        Reset your password
      </h1>

      {status === "checking" && (
        <div style={{ color: C.muted, fontSize: 14 }}>Checking reset link…</div>
      )}

      {status === "ready" && (
        <form
          onSubmit={handleSubmit}
          style={{
            background: C.surface,
            border: `1px solid ${C.border}`,
            borderRadius: 12,
            padding: 20,
            display: "flex",
            flexDirection: "column",
            gap: 12,
          }}
        >
          <p style={{ margin: 0, fontSize: 13, color: C.muted, lineHeight: 1.5 }}>
            Choose a new password. All existing sessions will be signed out.
          </p>
          <label htmlFor="reset-password" style={{ fontSize: 12, color: C.muted }}>
            New password
          </label>
          <input
            id="reset-password"
            data-testid="reset-password"
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="Min. 15 characters"
            minLength={15}
            autoComplete="new-password"
            required
            style={INPUT_STYLE}
          />
          <label htmlFor="reset-confirm-password" style={{ fontSize: 12, color: C.muted }}>
            Confirm new password
          </label>
          <input
            id="reset-confirm-password"
            data-testid="reset-confirm-password"
            type="password"
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
            placeholder="Re-enter new password"
            minLength={15}
            autoComplete="new-password"
            required
            style={INPUT_STYLE}
          />
          <button
            type="submit"
            data-testid="reset-submit"
            disabled={loading}
            style={{
              width: "100%",
              padding: "12px 24px",
              borderRadius: 8,
              border: "none",
              background: C.gold,
              color: "#0B0E14",
              fontSize: 14,
              fontWeight: 700,
              cursor: loading ? "default" : "pointer",
              fontFamily: "inherit",
              opacity: loading ? 0.7 : 1,
            }}
          >
            {loading ? "Working…" : "Set new password"}
          </button>
        </form>
      )}

      {(status === "success" || status === "error") && (
        <div
          data-testid="reset-status"
          role="status"
          aria-live="polite"
          style={{
            background: C.surface,
            border: `1px solid ${status === "success" ? "rgba(76,175,125,0.35)" : `${C.red}55`}`,
            borderRadius: 12,
            padding: "18px 20px",
            color: status === "success" ? C.green : C.red,
            fontSize: 14,
            lineHeight: 1.5,
          }}
        >
          {message}
        </div>
      )}

      <a
        href="/"
        style={{
          color: C.gold,
          fontSize: 13,
          fontWeight: 600,
          textDecoration: "none",
        }}
      >
        Back to sign in
      </a>
    </div>
  );
}
