"use client";
import { Suspense, useEffect } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import Shell from "@/components/Shell";
import { AuthProvider, useAuth } from "@/lib/useAuth";
import { buildLoginPath, currentPathFromLocation } from "@/lib/redirect";
import { C } from "@/lib/ui";

function FullPageState({ title, message, action, tone = "neutral" }) {
  const color = tone === "error" ? C.red : C.muted;
  return (
    <div
      role={tone === "error" ? "alert" : "status"}
      style={{
        minHeight: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: "24px 16px",
        background: C.base,
        color: C.text,
        boxSizing: "border-box",
      }}
    >
      <div
        style={{
          width: "100%",
          maxWidth: 420,
          background: C.surface,
          border: `1px solid ${C.border}`,
          borderRadius: 12,
          padding: "24px 22px",
          textAlign: "center",
        }}
      >
        <h1 style={{ fontSize: 18, fontWeight: 700, margin: "0 0 8px", color: C.text }}>{title}</h1>
        {message ? (
          <p style={{ fontSize: 13, lineHeight: 1.6, margin: 0, color }}>{message}</p>
        ) : null}
        {action ? <div style={{ marginTop: 16 }}>{action}</div> : null}
      </div>
    </div>
  );
}

function RetryButton({ onRetry }) {
  return (
    <button
      type="button"
      onClick={onRetry}
      style={{
        fontSize: 12.5,
        fontWeight: 700,
        color: C.gold,
        background: C.surface2,
        border: `1px solid ${C.border}`,
        borderRadius: 8,
        padding: "8px 16px",
        cursor: "pointer",
        fontFamily: "inherit",
      }}
    >
      Retry
    </button>
  );
}

function FullPageLoading({ message = "Checking your session…" }) {
  return <FullPageState title="StrikeNova" message={message} />;
}

/**
 * Shared deny-by-default boundary for every route inside the (app) group.
 * The shell and protected children render only after the backend confirms an
 * authenticated user. Loading, inactive-account, and session-verification
 * failures stay on a neutral full-page state without protected navigation.
 */
export function ProtectedAppGate({ children }) {
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const { isLoggedIn, loading, sessionError, accountInactive, sessionExpired, refresh } = useAuth();

  const currentPath = currentPathFromLocation(pathname, searchParams);
  // Inactive-account and session-verification failures stay on their own
  // full-page states instead of being reported as signed out.
  const shouldRedirect = !loading && !isLoggedIn && !accountInactive && !sessionError;

  useEffect(() => {
    if (!shouldRedirect) return;
    router.replace(buildLoginPath(currentPath, sessionExpired ? "expired" : null));
  }, [shouldRedirect, router, currentPath, sessionExpired]);

  if (loading) {
    return <FullPageLoading />;
  }

  if (accountInactive) {
    return (
      <FullPageState
        tone="error"
        title="Your account is not active"
        message={
          sessionError ||
          "Your StrikeNova account is not active. Protected pages are unavailable. Retry after the account is reactivated."
        }
        action={<RetryButton onRetry={refresh} />}
      />
    );
  }

  if (!isLoggedIn && sessionError) {
    return (
      <FullPageState
        tone="error"
        title="Could not check your session"
        message={sessionError}
        action={<RetryButton onRetry={refresh} />}
      />
    );
  }

  if (!isLoggedIn) {
    return (
      <FullPageLoading
        message={
          sessionExpired
            ? "Your session has expired. Redirecting to sign in…"
            : "Redirecting to sign in…"
        }
      />
    );
  }

  return <Shell>{children}</Shell>;
}

export default function AppLayout({ children }) {
  return (
    <AuthProvider>
      <Suspense fallback={<FullPageLoading />}>
        <ProtectedAppGate>{children}</ProtectedAppGate>
      </Suspense>
    </AuthProvider>
  );
}
