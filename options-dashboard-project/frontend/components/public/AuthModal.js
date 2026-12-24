"use client";
import { useState, useEffect, useLayoutEffect, useRef, useCallback } from "react";
import { C } from "@/lib/ui";
import {
  loginUrl,
  registerAccount,
  resendVerification,
  forgotPassword,
} from "@/lib/api";
import {
  ensureBackendReady,
  isAbortError,
  READINESS_MESSAGES,
} from "@/lib/backendReadiness";
import {
  createGoogleAuthFlow,
  isAuthFlowCancelled,
  GOOGLE_AUTH_MESSAGES,
} from "@/lib/googleAuthFlow";
import { createCancellationRegistry } from "@/lib/cancellationRegistry";
import {
  createEmailLoginFlow,
  EMAIL_LOGIN_MESSAGES,
  isEmailLoginPendingError,
} from "@/lib/emailLoginFlow";
import {
  createResetPasswordFlow,
  resetPasswordErrorMessage,
} from "@/lib/resetPasswordFlow";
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

// Layout effects run synchronously on the client (so a prop-driven close
// cancels readiness before any queued promise microtask can dispatch a POST)
// while staying warning-free during static/server rendering.
const useIsomorphicLayoutEffect =
  typeof window !== "undefined" ? useLayoutEffect : useEffect;

/**
 * Google Sign-In using OAuth redirect flow.
 * Redirects to Google's auth page — can never be blocked by popup blockers
 * or browser extensions. After sign-in, Google redirects back with an
 * id_token that we send to POST /auth/google.
 */
function GoogleSignInButton({ onError, disabled = false, cancellationRegistry }) {
  const flowRef = useRef(null);
  const mountedRef = useRef(true);
  const [phase, setPhase] = useState("idle"); // idle | checking | waking | initializing | redirecting

  if (flowRef.current === null) {
    flowRef.current = createGoogleAuthFlow({ clientId: GOOGLE_CLIENT_ID });
  }

  // Register the flow's cancellation with the parent modal so every close
  // path (close button, Escape, backdrop, prop-driven close, unmount) cancels
  // synchronously, before the passive unmount cleanup below runs.
  useIsomorphicLayoutEffect(() => {
    if (!cancellationRegistry || typeof cancellationRegistry.register !== "function") {
      return undefined;
    }
    const unregister = cancellationRegistry.register(() => flowRef.current?.cancel());
    return () => {
      // Cancel before unregistering so a direct child unmount stays synchronous
      // regardless of parent/child layout-cleanup ordering.
      flowRef.current?.cancel();
      unregister();
    };
  }, [cancellationRegistry]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      // Unmount/close: stop the readiness wait and suppress navigation and
      // any stale UI update. Nothing is replayed on a later mount.
      flowRef.current?.cancel();
    };
  }, []);

  const handleGoogleClick = () => {
    // An email login POST may already be in flight (including one kept alive
    // across a modal close/reopen); never start a competing auth redirect.
    if (disabled) return;
    if (!GOOGLE_CLIENT_ID) {
      onError(GOOGLE_AUTH_MESSAGES.notConfigured);
      return;
    }

    // Phase A security: wait for the staging backend (it may be waking from
    // a cold start), then request HMAC-signed state once. The backend
    // generates a random nonce, embeds it in HMAC-signed state, and returns
    // the state string. We include:
    //   - state: the HMAC-signed blob (returned to backend for validation)
    //   - nonce: the backend nonce Google embeds in the ID token
    // On callback, we send both state and credential to the backend.
    // The backend validates the HMAC, extracts the expected nonce, and
    // compares it against the JWT nonce claim.
    onError("");
    setPhase("checking");
    flowRef.current
      .start({
        onWaking: () => {
          if (mountedRef.current) setPhase("waking");
        },
        onPhase: (next) => {
          if (mountedRef.current) setPhase(next);
        },
      })
      .then(() => {
        // Navigation was initiated; keep the button busy until the page unloads.
        if (mountedRef.current) setPhase("redirecting");
      })
      .catch((err) => {
        if (!mountedRef.current || isAuthFlowCancelled(err)) return;
        setPhase("idle");
        onError(err?.message || GOOGLE_AUTH_MESSAGES.initializeFailed);
      });
  };

  const busy = phase !== "idle";
  const blocked = busy || disabled;
  const statusText =
    phase === "waking"
      ? READINESS_MESSAGES.waking
      : phase === "checking" || phase === "initializing"
        ? "Checking server…"
        : phase === "redirecting"
          ? "Redirecting to Google…"
          : "";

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
        disabled={blocked}
        aria-busy={busy}
        style={{
          width: "100%",
          padding: "12px 24px",
          borderRadius: 8,
          border: `1px solid ${C.border}`,
          background: "transparent",
          color: C.text,
          fontSize: 14,
          fontWeight: 600,
          cursor: blocked ? "wait" : "pointer",
          opacity: blocked ? 0.75 : 1,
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
      {statusText && (
        <div
          data-testid="auth-google-status"
          role="status"
          aria-live="polite"
          style={{
            marginTop: 8,
            textAlign: "center",
            fontSize: 12,
            color: C.muted,
          }}
        >
          {statusText}
        </div>
      )}
    </div>
  );
}

export default function AuthModal({ open, onClose, onAuth }) {
  const router = useRouter();
  const [tab, setTab] = useState("signin");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  // 2026-09-16 plan Task 3: after local registration the account is UNVERIFIED.
  // The modal shows a verification-required state with a resend action instead
  // of auto-logging in. The pending email is transient component state only.
  const [verificationPending, setVerificationPending] = useState("");
  // Resend lifecycle: idle | loading | sent | error. The control stays mounted
  // in every state so a failed/rate-limited request never removes the retry
  // path, and the pending email survives close/reopen of this mounted modal.
  const [resendStatus, setResendStatus] = useState("idle");
  const [resendNotice, setResendNotice] = useState("");
  // Holds the unique id of the resend request currently in flight (or null).
  // Keying by request identity rather than email keeps a late response from a
  // superseded request (including a same-email re-registration) from changing
  // the state of, or releasing the guard for, a newer pending episode.
  const resendInFlightRef = useRef(null);
  const resendRequestSeqRef = useRef(0);
  const verificationPendingRef = useRef("");
  // Password-recovery view (2026-09-16 plan Task 4). The submitted email is
  // transient component state; the backend always answers generically so the
  // UI cannot reveal whether an account exists.
  const [forgotOpen, setForgotOpen] = useState(false);
  const [forgotSent, setForgotSent] = useState(false);
  // Reset completion (Task 4): the emailed link carries the raw token; the
  // user pastes it here. The token lives ONLY in transient component state.
  const [resetToken, setResetToken] = useState("");
  const [resetNewPassword, setResetNewPassword] = useState("");
  // Cold-start status for the email/reset forms: true while waiting for the
  // staging backend to answer GET /readiness.
  const [waking, setWaking] = useState(false);
  const panelRef = useRef(null);
  const abortRef = useRef(null);
  const mountedRef = useRef(true);
  const openRef = useRef(open);
  openRef.current = open;
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const onAuthRef = useRef(onAuth);
  onAuthRef.current = onAuth;
  const handoffTimerRef = useRef(null);
  const pendingHandoffRef = useRef(null);
  const handoffDoneRef = useRef(false);
  const closedRef = useRef(!open);
  const [handoffPending, setHandoffPending] = useState(false);

  const emailLoginFlowRef = useRef(null);
  if (emailLoginFlowRef.current === null) {
    emailLoginFlowRef.current = createEmailLoginFlow();
  }
  const resetFlowRef = useRef(null);
  if (resetFlowRef.current === null) {
    resetFlowRef.current = createResetPasswordFlow();
  }
  const googleCancellationRef = useRef(null);
  if (googleCancellationRef.current === null) {
    googleCancellationRef.current = createCancellationRegistry();
  }

  const cancelInFlightWork = () => {
    abortRef.current?.abort();
    resetFlowRef.current?.cancel();
    emailLoginFlowRef.current?.close();
    googleCancellationRef.current?.cancel();
  };

  // Synchronous cancellation on the close render (defence in depth for a
  // prop-driven close that arrives while a readiness wait is resolving).
  // The flow methods only mark/abort JS state; they never call setState.
  if (!open) {
    closedRef.current = true;
    cancelInFlightWork();
  } else {
    closedRef.current = false;
  }

  const runPendingHandoffIfAny = () => {
    if (!pendingHandoffRef.current) return false;
    if (handoffTimerRef.current) {
      clearTimeout(handoffTimerRef.current);
      handoffTimerRef.current = null;
    }
    const pending = pendingHandoffRef.current;
    pendingHandoffRef.current = null;
    pending();
    return true;
  };

  const performHandoff = () => {
    if (handoffDoneRef.current) return;
    handoffDoneRef.current = true;
    if (handoffTimerRef.current) {
      clearTimeout(handoffTimerRef.current);
      handoffTimerRef.current = null;
    }
    pendingHandoffRef.current = null;
    if (mountedRef.current) setHandoffPending(false);
    onCloseRef.current?.();
    const appUrl = process.env.NEXT_PUBLIC_APP_URL || "";
    if (appUrl) {
      window.location.assign(`${appUrl}/dashboard`);
    } else if (onAuthRef.current) {
      onAuthRef.current();
    } else {
      router.replace("/dashboard");
    }
  };

  // All user-driven close paths cancel synchronously BEFORE notifying the
  // parent, so a readiness wait that resolves between the click and React's
  // re-render can never dispatch a login/reset POST or the Google state POST.
  const requestClose = () => {
    closedRef.current = true;
    cancelInFlightWork();
    if (!runPendingHandoffIfAny()) onCloseRef.current?.();
  };

  // Unmount: cancel any in-flight readiness waits (including the child-owned
  // Google flow) so no stale state updates or auth requests follow. A login
  // POST that was already dispatched is kept
  // alive by the flow so its success can still hand off; its UI callbacks are
  // suppressed because the component is gone.
  useIsomorphicLayoutEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      cancelInFlightWork();
      runPendingHandoffIfAny();
    };
  }, []);

  // Reset state on open/close. Closing cancels readiness waits that have not
  // yet dispatched a POST. A dispatched email login stays alive (the backend
  // may already have set the session cookie) and its success still hands off.
  useIsomorphicLayoutEffect(() => {
    if (!open) {
      cancelInFlightWork();
      runPendingHandoffIfAny();
      return;
    }
    emailLoginFlowRef.current?.open();
    setTab("signin");
    setEmail("");
    setPassword("");
    setDisplayName("");
    setError("");
    setSuccess("");
    // Reopening while a login POST is still in flight keeps the busy state
    // and pending notice so a second credentialed login cannot be started.
    setLoading(Boolean(emailLoginFlowRef.current?.isActive()));
    // Pending-verification state (email, resend status/notice) is intentionally
    // kept across close/reopen so the resend recovery path stays reachable.
    setForgotOpen(false);
    setForgotSent(false);
    setWaking(false);
  }, [open]);

  // Close on Escape
  useEffect(() => {
    if (!open) return;
    const onKey = (e) => {
      if (e.key === "Escape") requestClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  // Lock body scroll
  useEffect(() => {
    if (!open) return;
    const prev = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => { document.body.style.overflow = prev; };
  }, [open]);

  if (!open) return null;

  const scheduleHandoff = () => {
    if (handoffDoneRef.current || pendingHandoffRef.current) return;
    if (mountedRef.current) {
      // A successful sign-in ends the registration-verification episode.
      setVerificationPending("");
      verificationPendingRef.current = "";
      setResendStatus("idle");
      setResendNotice("");
      resendInFlightRef.current = null;
    }
    if (mountedRef.current && openRef.current) {
      setSuccess("Authenticated! Redirecting…");
      setLoading(false);
      setWaking(false);
      setHandoffPending(true);
      const run = () => performHandoff();
      pendingHandoffRef.current = run;
      handoffTimerRef.current = setTimeout(() => {
        handoffTimerRef.current = null;
        pendingHandoffRef.current = null;
        performHandoff();
      }, 400);
    } else {
      // Modal closed or component unmounted after the POST was dispatched:
      // the browser may already hold a session, so complete the handoff now.
      performHandoff();
    }
  };

  const beginBackendWait = () => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    return controller;
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    const loginFlow = emailLoginFlowRef.current;
    const resetFlow = resetFlowRef.current;
    // Never start a second credentialed submission, or race a login POST that
    // was kept alive across close/reopen, a pending handoff, or a reset.
    if (
      handoffDoneRef.current ||
      pendingHandoffRef.current ||
      loginFlow?.isActive() ||
      resetFlow?.isActive()
    ) {
      return;
    }
    setError("");
    setSuccess("");
    setWaking(false);

    if (tab === "signin" && !forgotOpen) {
      setLoading(true);
      try {
        await loginFlow.start({
          email,
          password,
          shouldDispatch: () =>
            mountedRef.current && openRef.current && !closedRef.current,
          onWaking: () => {
            if (mountedRef.current && openRef.current) setWaking(true);
          },
          onPosted: () => {
            if (mountedRef.current && openRef.current) {
              setWaking(false);
              setLoading(true);
            }
          },
          onSuccess: () => {
            // Delivered even if the modal is closed/unmounted after dispatch.
            scheduleHandoff();
          },
          onError: (err) => {
            if (!mountedRef.current || !openRef.current) return;
            setWaking(false);
            setError(err?.message || "Authentication failed. Please try again.");
            setLoading(false);
          },
        });
      } catch (err) {
        if (!isEmailLoginPendingError(err) && mountedRef.current && openRef.current) {
          setWaking(false);
          setError(err?.message || "Authentication failed. Please try again.");
          setLoading(false);
        }
      }
      return;
    }

    // Forgot-password / registration: not session-establishing. Closing the
    // modal during readiness aborts the wait and no POST is sent.
    setLoading(true);
    const controller = beginBackendWait();
    const stillCurrent = () =>
      mountedRef.current && openRef.current && !controller.signal.aborted;
    try {
      // Cold-start guard: wait for the staging backend before the single auth
      // POST below. Only readiness is retried here — the auth POST itself is
      // never retried or replayed.
      await ensureBackendReady({
        signal: controller.signal,
        onWaking: () => {
          if (stillCurrent()) setWaking(true);
        },
      });
      if (!stillCurrent()) return;
      setWaking(false);

      if (forgotOpen) {
        // Enumeration-resistant by backend contract: identical response for
        // known and unknown addresses. Nothing here reveals account state.
        await forgotPassword(email);
        if (!stillCurrent()) return;
        setForgotSent(true);
        setLoading(false);
      } else {
        // 2026-09-16 plan Task 3: registration no longer auto-logins.
        // The backend creates the account UNVERIFIED and emails a
        // single-use verification link; the user must verify, then sign in.
        await registerAccount(email, password, displayName);
        if (!stillCurrent()) return;
        setVerificationPending(email);
        verificationPendingRef.current = email;
        setResendStatus("idle");
        setResendNotice("");
        resendInFlightRef.current = null;
        setLoading(false);
      }
    } catch (err) {
      if (!stillCurrent() || isAbortError(err)) return;
      setWaking(false);
      setError(err.message || "Authentication failed. Please try again.");
      setLoading(false);
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
    }
  };

  const handleResetSubmit = async (e) => {
    e.preventDefault();
    const flow = resetFlowRef.current;
    const loginFlow = emailLoginFlowRef.current;
    if (
      !flow ||
      flow.isActive() ||
      loginFlow?.isActive() ||
      handoffDoneRef.current ||
      pendingHandoffRef.current
    ) {
      return;
    }
    setError("");
    setSuccess("");
    setWaking(false);
    setLoading(true);
    await flow.start({
      token: resetToken,
      newPassword: resetNewPassword,
      shouldDispatch: () =>
        mountedRef.current && openRef.current && !closedRef.current,
      onWaking: () => {
        if (mountedRef.current && openRef.current) setWaking(true);
      },
      onSuccess: () => {
        if (!mountedRef.current || !openRef.current) return;
        setWaking(false);
        setLoading(false);
        setSuccess("Password updated. Please sign in with your new password.");
        setResetToken("");
        setResetNewPassword("");
        setForgotOpen(false);
      },
      onError: (err) => {
        if (!mountedRef.current || !openRef.current) return;
        setWaking(false);
        setLoading(false);
        setError(resetPasswordErrorMessage(err));
      },
    });
  };

  const handleResendVerification = async () => {
    const targetEmail = verificationPending;
    if (!targetEmail || resendInFlightRef.current !== null) return;
    // Synchronous guard so rapid repeated clicks dispatch only one request.
    // Each dispatch gets a unique identity; a response is only allowed to
    // update state (or release the guard) while its own request is still the
    // active in-flight request for the current pending episode.
    const requestId = resendRequestSeqRef.current + 1;
    resendRequestSeqRef.current = requestId;
    resendInFlightRef.current = requestId;
    setResendStatus("loading");
    setResendNotice("");
    setError("");
    const stillCurrent = () =>
      mountedRef.current &&
      verificationPendingRef.current === targetEmail &&
      resendInFlightRef.current === requestId;
    try {
      await resendVerification(targetEmail);
      if (!stillCurrent()) return;
      setResendStatus("sent");
      // Neutral: the request being accepted never proves delivery.
      setResendNotice(
        "If this address still needs verification, a new link has been requested. Check your inbox, including spam, before requesting another."
      );
    } catch (err) {
      if (!stillCurrent()) return;
      setResendStatus("error");
      setError(
        err?.response?.status === 429
          ? "Too many requests. Please wait a moment before requesting another link."
          : "We couldn't request a new link right now. Please try again."
      );
    } finally {
      if (resendInFlightRef.current === requestId) {
        resendInFlightRef.current = null;
        if (mountedRef.current && verificationPendingRef.current === targetEmail) {
          setResendStatus((current) => (current === "loading" ? "error" : current));
        }
      }
    }
  };

  const handleBackdrop = (e) => {
    if (e.target === e.currentTarget) requestClose();
  };

  return (
    <div
      data-testid="auth-modal-backdrop"
      onClick={handleBackdrop}
      role="dialog"
      aria-modal="true"
      aria-label="Authentication"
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
          data-testid="auth-modal-close"
          onClick={requestClose}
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
              OD
            </span>
            <span style={{ fontSize: 14, fontWeight: 800, letterSpacing: 1.2, color: C.text }}>
              STRIKENOVA
            </span>
          </div>
          <div style={{ fontSize: 18, fontWeight: 700, color: C.text, marginTop: 8 }}>
            {tab === "signin" ? "Welcome back" : "Create your account"}
          </div>
        </div>

        {/* Tabs */}
        <div style={{ display: "flex", borderRadius: 8, border: `1px solid ${C.border}`, overflow: "hidden", marginBottom: 20 }}>
          {[
            { key: "signin", label: "Sign In" },
            { key: "signup", label: "Create Account" },
          ].map((t) => (
            <button
              key={t.key}
              data-testid={`auth-tab-${t.key}`}
              onClick={() => { setTab(t.key); setError(""); setSuccess(""); }}
              style={{
                flex: 1,
                padding: "9px 0",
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

        {/* Cold-start status for the email/reset forms */}
        {waking && (
          <div
            data-testid="auth-waking"
            role="status"
            aria-live="polite"
            style={{
              marginBottom: 14,
              padding: "10px 14px",
              borderRadius: 8,
              border: `1px solid ${C.border}`,
              background: "rgba(201,161,90,0.06)",
              color: C.muted,
              fontSize: 13,
              textAlign: "center",
            }}
          >
            {READINESS_MESSAGES.waking}
          </div>
        )}

        {/* A dispatched login POST survives modal close/reopen. Keep the
            pending state visible so the user cannot start a second login. */}
        {loading && emailLoginFlowRef.current?.isActive() && !waking && (
          <div
            data-testid="auth-login-pending"
            role="status"
            aria-live="polite"
            style={{
              marginBottom: 14,
              padding: "10px 14px",
              borderRadius: 8,
              border: `1px solid ${C.border}`,
              background: "rgba(201,161,90,0.06)",
              color: C.muted,
              fontSize: 13,
              textAlign: "center",
            }}
          >
            {EMAIL_LOGIN_MESSAGES.pendingNotice}
          </div>
        )}

        {/* Verification-required state (2026-09-16 plan Task 3) */}
        {verificationPending && (
          <div
            data-testid="auth-verification-required"
            style={{
              marginBottom: 14,
              padding: "14px 16px",
              borderRadius: 8,
              border: `1px solid ${C.gold}`,
              background: "rgba(201,161,90,0.08)",
              color: C.text,
              fontSize: 13,
              lineHeight: 1.5,
            }}
          >
            <div style={{ fontWeight: 700, color: C.gold, marginBottom: 6 }}>
              Check your email
            </div>
            If this address needs verification, check your inbox for a verification
            link sent to{" "}
            <strong>{verificationPending}</strong>. Click the link to verify your
            account, then sign in. You can request a new link if it does not arrive.
            {resendStatus === "loading" && (
              <div
                data-testid="auth-resend-status"
                role="status"
                aria-live="polite"
                style={{ marginTop: 8, color: C.muted }}
              >
                Requesting a new verification link…
              </div>
            )}
            {resendStatus === "sent" && resendNotice && (
              <div
                data-testid="auth-resend-status"
                role="status"
                aria-live="polite"
                style={{ marginTop: 8, color: C.green }}
              >
                {resendNotice}
              </div>
            )}
            <button
              type="button"
              data-testid="auth-resend-verification"
              onClick={handleResendVerification}
              disabled={resendStatus === "loading"}
              aria-busy={resendStatus === "loading" ? "true" : undefined}
              style={{
                display: "block",
                marginTop: 8,
                background: "none",
                border: "none",
                color: C.gold,
                fontSize: 13,
                fontWeight: 600,
                cursor: resendStatus === "loading" ? "default" : "pointer",
                opacity: resendStatus === "loading" ? 0.6 : 1,
                padding: 0,
                textDecoration: "underline",
                fontFamily: "inherit",
              }}
            >
              {resendStatus === "loading"
                ? "Requesting new link…"
                : resendStatus === "sent"
                  ? "Resend verification email again"
                  : "Resend verification email"}
            </button>
          </div>
        )}

        {/* Password recovery (2026-09-16 plan Task 4) */}
        {forgotOpen && (
          <div
            data-testid="auth-forgot-panel"
            style={{ marginBottom: 14, fontSize: 13, color: C.text, lineHeight: 1.5 }}
          >
            {forgotSent && (
              <div
                data-testid="auth-forgot-sent"
                style={{
                  padding: "10px 14px",
                  borderRadius: 8,
                  border: `1px solid ${C.green}`,
                  background: "rgba(76,175,125,0.08)",
                  color: C.green,
                  marginBottom: 12,
                }}
              >
                If that email has an account, a reset link is on its way.
              </div>
            )}
            {/* Complete the reset: paste the token from the reset email and
                choose a new password. No session is created on success. */}
            <form
              data-testid="auth-reset-form"
              onSubmit={handleResetSubmit}
              style={{ display: "flex", flexDirection: "column", gap: 10 }}
            >
              <input
                type="text"
                data-testid="auth-reset-token"
                placeholder="Reset token from your email"
                value={resetToken}
                onChange={(e) => setResetToken(e.target.value)}
                required
                autoComplete="off"
                style={INPUT_STYLE}
              />
              <input
                type="password"
                data-testid="auth-reset-password"
                placeholder="New password (min. 8 characters)"
                value={resetNewPassword}
                onChange={(e) => setResetNewPassword(e.target.value)}
                required
                minLength={8}
                autoComplete="new-password"
                style={INPUT_STYLE}
              />
              <button
                type="submit"
                data-testid="auth-reset-submit"
                disabled={loading || handoffPending}
                style={{ ...GOLD_BTN, opacity: loading || handoffPending ? 0.7 : 1 }}
              >
                {loading ? "Updating…" : "Set new password"}
              </button>
            </form>
            <button
              type="button"
              data-testid="auth-forgot-back"
              onClick={() => { setForgotOpen(false); setError(""); setSuccess(""); }}
              style={{
                background: "none",
                border: "none",
                color: C.gold,
                fontSize: 13,
                fontWeight: 600,
                cursor: "pointer",
                padding: 0,
                textDecoration: "underline",
                fontFamily: "inherit",
              }}
            >
              ← Back to sign in
            </button>
          </div>
        )}

        {/* Error */}
        {error && (
          <div
            data-testid="auth-error"
            role="alert"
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
            role="status"
            aria-live="polite"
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
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", marginBottom: 4 }}>
              <label htmlFor="auth-password" style={{ fontSize: 12, color: C.muted }}>
                Password
              </label>
              {tab === "signin" && !forgotOpen && (
                <button
                  type="button"
                  data-testid="auth-forgot-link"
                  onClick={() => { setForgotOpen(true); setError(""); setSuccess(""); }}
                  style={{
                    background: "none",
                    border: "none",
                    color: C.gold,
                    fontSize: 11,
                    fontWeight: 600,
                    cursor: "pointer",
                    padding: 0,
                    fontFamily: "inherit",
                  }}
                >
                  Forgot password?
                </button>
              )}
            </div>
            <input
              id="auth-password"
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={tab === "signin" ? "Enter your password" : "Min. 8 characters"}
              required={!forgotOpen}
              minLength={tab === "signup" ? 8 : undefined}
              autoComplete={tab === "signin" ? "current-password" : "new-password"}
              style={INPUT_STYLE}
              onFocus={(e) => { e.target.style.borderColor = C.gold; }}
              onBlur={(e) => { e.target.style.borderColor = C.border; }}
            />
          </div>

          <button
            type="submit"
            data-testid="auth-submit"
            disabled={loading || handoffPending}
            style={{ ...GOLD_BTN, opacity: loading || handoffPending ? 0.7 : 1 }}
          >
            {loading
              ? "Please wait…"
              : forgotOpen
                ? "Send reset link"
                : tab === "signin"
                  ? "Sign In"
                  : "Create Account"}
          </button>
        </form>

        {/* Divider */}
        <div style={{ display: "flex", alignItems: "center", gap: 12, margin: "20px 0" }}>
          <div style={{ flex: 1, height: 1, background: C.border }} />
          <span style={{ fontSize: 12, color: C.faint, whiteSpace: "nowrap" }}>or continue with</span>
          <div style={{ flex: 1, height: 1, background: C.border }} />
        </div>

        {/* Google Sign-In */}
        <GoogleSignInButton
          disabled={loading || handoffPending}
          onError={(msg) => setError(msg)}
          cancellationRegistry={googleCancellationRef.current}
        />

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

        {/* Footer note */}
        <div style={{ marginTop: 20, textAlign: "center", fontSize: 11, color: C.faint, lineHeight: 1.5 }}>
          By continuing, you agree to our Terms of Service.
          <br />
          Your credentials are encrypted and never shared.
        </div>
      </div>
    </div>
  );
}
