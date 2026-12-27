"use client";
import { useEffect, useRef, useState } from "react";
import { C } from "@/lib/ui";
import { completeClaim } from "@/lib/api";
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
 * F-01: Legacy account owner-claim page.
 *
 * The claim email links to /claim-account#token=... . The owner sets a new
 * password, which verifies the email, activates the account, revokes all
 * existing sessions, and clears untrusted legacy Google links. The token is
 * scrubbed from the URL and never rendered or logged.
 */
export default function ClaimAccountPage() {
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
    if (!captured?.token || captured.action !== "claim") {
      setStatus("error");
      setMessage(
        "This account claim link is missing or invalid. Request a new claim email and try again."
      );
      return;
    }
    setToken(captured.token);
    setStatus("ready");
  }, []);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setMessage("");
    if (password.length < 12) {
      setStatus("error");
      setMessage("Password must be at least 12 characters.");
      return;
    }
    if (password !== confirmPassword) {
      setStatus("error");
      setMessage("Passwords do not match.");
      return;
    }
    setLoading(true);
    try {
      const data = await completeClaim(token, password);
      setPassword("");
      setConfirmPassword("");
      setStatus("success");
      setMessage(
        data?.message || "Account claim complete. Sign in with your new password."
      );
    } catch (err) {
      setStatus("error");
      setMessage(err?.message || "Invalid or expired claim token.");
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
        Claim your account
      </h1>

      {status === "checking" && (
        <div style={{ color: C.muted, fontSize: 14 }}>Checking claim link…</div>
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
            Set a new password to verify ownership of this account. All existing
            sessions will be signed out.
          </p>
          <label
            htmlFor="claim-password"
            style={{ fontSize: 12, color: C.muted }}
          >
            New password
          </label>
          <input
            id="claim-password"
            data-testid="claim-password"
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="Min. 12 characters"
            minLength={12}
            autoComplete="new-password"
            required
            style={INPUT_STYLE}
          />
          <label
            htmlFor="claim-confirm-password"
            style={{ fontSize: 12, color: C.muted }}
          >
            Confirm new password
          </label>
          <input
            id="claim-confirm-password"
            data-testid="claim-confirm-password"
            type="password"
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
            placeholder="Re-enter new password"
            minLength={12}
            autoComplete="new-password"
            required
            style={INPUT_STYLE}
          />
          <button
            type="submit"
            data-testid="claim-submit"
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
          data-testid="claim-status"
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
        href="/settings"
        style={{
          color: C.gold,
          fontSize: 13,
          fontWeight: 600,
          textDecoration: "none",
        }}
      >
        Go to sign in
      </a>
    </div>
  );
}
