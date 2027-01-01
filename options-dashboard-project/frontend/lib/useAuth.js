"use client";
import { createContext, createElement, useContext, useState, useEffect, useCallback, useRef } from "react";
import {
  getSessionId,
  setSessionId,
  clearSessionId,
  captureSessionFromUrl,
  captureGoogleIdTokenFromUrl,
} from "./session";
import { getStatus, getMe, logoutUser, loginEmail, registerEmail, loginGoogle } from "./api";

const AuthContext = createContext(null);

/**
 * Central auth hook for the StrikeNova frontend.
 *
 * - Checks session validity on mount
 * - Provides login (email), register, logout
 * - Exposes the authenticated user's identity
 * - Never exposes tokens or credentials
 *
 * Error categories are kept distinct:
 *   - sessionError: failures from checkAuth() (session validation)
 *   - authError:    failures from login()/register()/loginWithGoogle() (submission)
 *   - logoutError:  failures from logout()
 */
function useAuthState(enabled = true) {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);
  const [sessionError, setSessionError] = useState(null);
  const [authError, setAuthError] = useState(null);
  const [logoutError, setLogoutError] = useState(null);
  const [accountInactive, setAccountInactive] = useState(false);
  // True when the backend rejected the stored session with HTTP 401, so the
  // login page can show a distinct expired-session reason.
  const [sessionExpired, setSessionExpired] = useState(false);
  const authRequestId = useRef(0);
  const logoutInProgress = useRef(false);

  const clearAuthError = useCallback(() => setAuthError(null), []);

  // Backward-compatible alias for the session-check error.
  const error = sessionError;

  // Capture session from OAuth callback URL fragment on mount
  useEffect(() => {
    if (!enabled) return;
    captureSessionFromUrl();

    // Handle Google OAuth redirect callback
    const googleResult = captureGoogleIdTokenFromUrl();
    if (googleResult) {
      // Send the Google id_token to our backend
      loginWithGoogle(googleResult.idToken).catch(() => {
        // Error is already handled by loginWithGoogle
      });
    }
  }, [enabled]);

  // Check auth status on mount and when session changes. The backend is
  // authoritative: a valid cookie-backed session must work even when no
  // session ID is readable from browser storage.
  const checkAuth = useCallback(async () => {
    // Do not let a check started during logout change auth state or make
    // requests. The guard is released only after local logout cleanup.
    if (logoutInProgress.current) return;
    const requestId = authRequestId.current + 1;
    authRequestId.current = requestId;
    setLoading(true);
    setAccountInactive(false);
    try {
      const status = await getStatus();
      if (requestId !== authRequestId.current) return;
      if (!status.logged_in) {
        clearSessionId();
        setUser(null);
        setSessionError(null);
        setAccountInactive(false);
        setSessionExpired(false);
        return;
      }
      const me = await getMe();
      if (requestId !== authRequestId.current) return;
      setUser(me);
      setSessionError(null);
      setLogoutError(null);
      setAccountInactive(false);
      setSessionExpired(false);
    } catch (e) {
      if (requestId !== authRequestId.current) return;
      const status = e?.response?.status;
      if (status === 401) {
        // The backend rejected the session: clear the stale session ID.
        clearSessionId();
        setUser(null);
        setSessionError(null);
        setLogoutError(null);
        setAccountInactive(false);
        setSessionExpired(true);
      } else if (status === 403) {
        // Inactive account: keep the stored session ID, but remove the
        // in-memory user so protected content is denied immediately.
        setUser(null);
        setSessionError(e?.message || "StrikeNova account is not active");
        setAccountInactive(true);
        setSessionExpired(false);
      } else {
        // Network and server errors are not proof that the session is
        // invalid: keep the stored session ID and show an error/retry state.
        setSessionError(e?.message || "Failed to check auth status");
      }
    } finally {
      if (requestId === authRequestId.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (enabled) checkAuth();
  }, [enabled, checkAuth]);

  const login = useCallback(async (email, password) => {
    setAuthError(null);
    try {
      const result = await loginEmail(email, password);
      // Invalidate status checks that started before this login succeeded.
      authRequestId.current += 1;
      if (result.session_id) {
        setSessionId(result.session_id);
      }
      setUser(result.user || null);
      setLoading(false);
      setAccountInactive(false);
      setSessionError(null);
      setSessionExpired(false);
      return result;
    } catch (e) {
      const msg = e?.response?.data?.detail || e.message || "Login failed";
      setAuthError(msg);
      throw new Error(msg);
    }
  }, []);

  const register = useCallback(async (email, password, displayName) => {
    setAuthError(null);
    try {
      const result = await registerEmail(email, password, displayName);
      return result;
    } catch (e) {
      const msg = e?.response?.data?.detail || e.message || "Registration failed";
      setAuthError(msg);
      throw new Error(msg);
    }
  }, []);

  const loginWithGoogle = useCallback(async (credential, state) => {
    setAuthError(null);
    try {
      const result = await loginGoogle(credential, state);
      // Invalidate status checks that started before this login succeeded.
      authRequestId.current += 1;
      if (result.session_id) {
        setSessionId(result.session_id);
      }
      setUser(result.user || null);
      setLoading(false);
      setAccountInactive(false);
      setSessionError(null);
      setSessionExpired(false);
      return result;
    } catch (e) {
      const msg = e?.response?.data?.detail || e.message || "Google login failed";
      setAuthError(msg);
      throw new Error(msg);
    }
  }, []);

  const logout = useCallback(async () => {
    if (logoutInProgress.current) return;
    logoutInProgress.current = true;
    // Invalidate any in-flight auth check so it cannot restore the user.
    authRequestId.current += 1;
    setLogoutError(null);

    let result = "success"; // "success" | "already-invalid" | "failed"
    let errorMsg = null;
    const hadLocalSession = !!getSessionId();
    try {
      await logoutUser();
    } catch (e) {
      const status = e?.response?.status;
      if (status === 401 && hadLocalSession) {
        // A stale X-Session-Id header can take precedence over a valid
        // cookie. Retry without the header so the backend evaluates the
        // cookie before we conclude the browser is signed out.
        try {
          await logoutUser({ skipSessionHeader: true });
        } catch (e2) {
          const status2 = e2?.response?.status;
          if (status2 === 401) {
            result = "already-invalid";
          } else {
            result = "failed";
            errorMsg = e2?.response?.data?.detail || e2?.message || "Sign-out failed.";
          }
        }
      } else if (status === 401) {
        // Server session is already invalid: treat as signed out.
        result = "already-invalid";
      } else {
        result = "failed";
        errorMsg = e?.response?.data?.detail || e?.message || "Sign-out failed.";
      }
    }

    // Invalidate any checks that started before or during logout.
    authRequestId.current += 1;

    if (result === "success" || result === "already-invalid") {
      clearSessionId();
      setUser(null);
      setSessionError(null);
      setAuthError(null);
      setLogoutError(null);
      setAccountInactive(false);
      setSessionExpired(false);
      setLoading(false);
    } else {
      // Preserve the authenticated user and session transport; surface error.
      setLogoutError(errorMsg);
      setLoading(false);
    }
    logoutInProgress.current = false;
  }, []);

  return {
    user,
    loading,
    sessionError,
    authError,
    logoutError,
    // Backward-compatible alias.
    error: sessionError,
    accountInactive,
    sessionExpired,
    isLoggedIn: !!user,
    login,
    loginWithGoogle,
    register,
    logout,
    clearAuthError,
    refresh: checkAuth,
  };
}

/** Shares one backend-authoritative auth state across the shell and its pages. */
export function AuthProvider({ children }) {
  const auth = useAuthState(true);
  return createElement(AuthContext.Provider, { value: auth }, children);
}

/**
 * Uses the shared provider state when present. Without a provider (for example
 * in isolated hook tests), it keeps a local backend-backed auth state.
 */
export function useAuth() {
  const context = useContext(AuthContext);
  const localAuth = useAuthState(context === null);
  return context ?? localAuth;
}
