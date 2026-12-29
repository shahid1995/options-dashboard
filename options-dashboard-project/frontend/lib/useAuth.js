"use client";
import { createContext, createElement, useContext, useState, useEffect, useCallback, useRef } from "react";
import {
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
 */
function useAuthState(enabled = true) {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [accountInactive, setAccountInactive] = useState(false);
  const authRequestId = useRef(0);
  const logoutInProgress = useRef(false);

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
        setError(null);
        setAccountInactive(false);
        return;
      }
      const me = await getMe();
      if (requestId !== authRequestId.current) return;
      setUser(me);
      setError(null);
      setAccountInactive(false);
    } catch (e) {
      if (requestId !== authRequestId.current) return;
      const status = e?.response?.status;
      if (status === 401) {
        // The backend rejected the session: clear the stale session ID.
        clearSessionId();
        setUser(null);
        setError(null);
        setAccountInactive(false);
      } else if (status === 403) {
        // Inactive account: keep the stored session ID, but remove the
        // in-memory user so protected content is denied immediately.
        setUser(null);
        setError(e?.message || "StrikeNova account is not active");
        setAccountInactive(true);
      } else {
        // Network and server errors are not proof that the session is
        // invalid: keep the stored session ID and show an error/retry state.
        setError(e?.message || "Failed to check auth status");
      }
    } finally {
      if (requestId === authRequestId.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (enabled) checkAuth();
  }, [enabled, checkAuth]);

  const login = useCallback(async (email, password) => {
    setError(null);
    try {
      const result = await loginEmail(email, password);
      if (result.session_id) {
        setSessionId(result.session_id);
      }
      setUser(result.user || null);
      setAccountInactive(false);
      return result;
    } catch (e) {
      const msg = e?.response?.data?.detail || e.message || "Login failed";
      setError(msg);
      throw new Error(msg);
    }
  }, []);

  const register = useCallback(async (email, password, displayName) => {
    setError(null);
    try {
      const result = await registerEmail(email, password, displayName);
      return result;
    } catch (e) {
      const msg = e?.response?.data?.detail || e.message || "Registration failed";
      setError(msg);
      throw new Error(msg);
    }
  }, []);

  const loginWithGoogle = useCallback(async (credential, state) => {
    setError(null);
    try {
      const result = await loginGoogle(credential, state);
      if (result.session_id) {
        setSessionId(result.session_id);
      }
      setUser(result.user || null);
      setAccountInactive(false);
      return result;
    } catch (e) {
      const msg = e?.response?.data?.detail || e.message || "Google login failed";
      setError(msg);
      throw new Error(msg);
    }
  }, []);

  const logout = useCallback(async () => {
    if (logoutInProgress.current) return;
    logoutInProgress.current = true;
    // Invalidate any in-flight auth check so it cannot restore the user.
    authRequestId.current += 1;
    try {
      await logoutUser();
    } catch {
      // Ignore logout errors — clear local state regardless
    }
    // Invalidate any checks that started before or during logout.
    authRequestId.current += 1;
    clearSessionId();
    setUser(null);
    setError(null);
    setAccountInactive(false);
    setLoading(false);
    logoutInProgress.current = false;
  }, []);

  return {
    user,
    loading,
    error,
    accountInactive,
    isLoggedIn: !!user,
    login,
    loginWithGoogle,
    register,
    logout,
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
