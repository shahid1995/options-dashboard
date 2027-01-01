import { useState, useEffect } from "react";
import { getStatus, isAuthError } from "./api";
import { captureSessionFromUrl } from "./session";

// Shared hook for the common signed-in session status check used by pages.
export function useSessionStatus() {
  const [loggedIn, setLoggedIn] = useState(null);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [statusError, setStatusError] = useState(null);
  const [statusRetry, setStatusRetry] = useState(0);

  useEffect(() => {
    captureSessionFromUrl();
    let cancelled = false;
    getStatus()
      .then((s) => {
        if (cancelled) return;
        setStatusError(null);
        setLoggedIn(!!s.logged_in);
        if (!s.logged_in) setSessionExpired(true);
      })
      .catch((e) => {
        if (cancelled) return;
        if (isAuthError(e)) {
          setSessionExpired(true);
          setLoggedIn(false);
        } else {
          setStatusError(e.message || "Could not verify your session");
        }
      });
    return () => {
      cancelled = true;
    };
  }, [statusRetry]);

  return {
    loggedIn,
    setLoggedIn,
    sessionExpired,
    setSessionExpired,
    statusError,
    setStatusError,
    statusRetry,
    setStatusRetry,
  };
}
