"use client";
import { useEffect, useRef, useState } from "react";
import { C } from "@/lib/ui";
import { verifyEmail } from "@/lib/api";
import { captureActionTokenFromUrl } from "@/lib/session";

/**
 * F-01: Email verification landing page.
 *
 * The backend verification email links to /verify-email#token=... . The token
 * is single-use, expiring, and scrubbed from the URL before the request is
 * sent. No token is ever rendered or logged.
 */
export default function VerifyEmailPage() {
  const [status, setStatus] = useState("loading");
  const [message, setMessage] = useState("Verifying your email…");
  const startedRef = useRef(false);

  useEffect(() => {
    if (startedRef.current) return;
    startedRef.current = true;

    const captured = captureActionTokenFromUrl();
    if (!captured?.token || captured.action !== "verify") {
      setStatus("error");
      setMessage(
        "This verification link is missing or invalid. Request a new verification email and try again."
      );
      return;
    }

    verifyEmail(captured.token)
      .then((data) => {
        setStatus("success");
        setMessage(data?.message || "Email verified. You can now sign in.");
      })
      .catch((err) => {
        setStatus("error");
        setMessage(err?.message || "Invalid or expired verification token.");
      });
  }, []);

  const color = status === "success" ? C.green : status === "error" ? C.red : C.text;
  const border =
    status === "success"
      ? "rgba(76,175,125,0.35)"
      : status === "error"
        ? `${C.red}55`
        : C.border;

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
        Verify your email
      </h1>
      <div
        data-testid="verify-email-status"
        role="status"
        aria-live="polite"
        style={{
          background: C.surface,
          border: `1px solid ${border}`,
          borderRadius: 12,
          padding: "18px 20px",
          color,
          fontSize: 14,
          lineHeight: 1.5,
        }}
      >
        {message}
      </div>
      <a
        href="/"
        style={{
          color: C.gold,
          fontSize: 13,
          fontWeight: 600,
          textDecoration: "none",
        }}
      >
        Back to StrikeNova
      </a>
    </div>
  );
}
