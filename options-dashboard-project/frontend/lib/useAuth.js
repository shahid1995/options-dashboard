"use client";
import { useState, useEffect, useCallback } from "react";
import {
  getSessionId,
  setSessionId,
  clearSessionId,
  captureSessionFromUrl,
  captureGoogleIdTokenFromUrl,
  consumeGoogleLinkIntent,
  setGoogleLinkResult,
} from "./session";
import {
  getStatus,
  getMe,
  logoutUser,
  loginEmail,
  registerEmail,
  loginGoogle,
  linkGoogle,
} from "./api";

/**
 * Central auth hook for the StrikeNova frontend.
 *
 * - Checks session validity on mount
 * - Provides login (email), register, logout
 * - Exposes the authenticated user's identity
 * - Never exposes tokens or credentials
 */
export function useAuth() {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  // Capture session from OAuth callback URL fragment on mount
  useEffect(() => {
    captureSessionFromUrl();
  }, []);

  // Check auth status on mount and when session changes
  const checkAuth = useCallback(async () => {
    try {
      const session = getSessionId();
      if (!session) {
        setUser(null);
        setLoading(false);
        return;
      }
      const status = await getStatus();
      if (!status.logged_in) {
        clearSessionId();
        setUser(null);
        setLoading(false);
        return;
      }
      const me = await getMe();
      setUser(me);
      setError(null);
    } catch (e) {
      clearSessionId();
      setUser(null);
      if (e?.response?.status !== 401) {
        setError(e.message || "Failed to check auth status");
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    checkAuth();
  }, [checkAuth]);

  const login = useCallback(async (email, password) => {
    setError(null);
    try {
      const result = await loginEmail(email, password);
      if (result.session_id) {
        setSessionId(result.session_id);
      }
      setUser(result.user || null);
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
      return result;
    } catch (e) {
      const msg = e?.response?.data?.detail || e.message || "Google login failed";
      setError(msg);
      throw new Error(msg);
    }
  }, []);

  // Handle Google OAuth redirect callback on authenticated pages.
  // F-01: state/nonce must be forwarded to the backend, and a link-intent
  // redirect calls the authenticated /auth/google/link endpoint instead of
  // silently attempting a login.
  useEffect(() => {
    const googleResult = captureGoogleIdTokenFromUrl();
    if (!googleResult) return;

    const linkRedirect = consumeGoogleLinkIntent();
    if (linkRedirect) {
      linkGoogle(googleResult.idToken, googleResult.state)
        .then(() => {
          setGoogleLinkResult({ success: true, message: "Google account linked." });
          window.location.assign(linkRedirect);
        })
        .catch((e) => {
          const msg =
            e?.response?.data?.detail || e.message || "Google link failed. Please try again.";
          setGoogleLinkResult({ success: false, message: msg });
          window.location.assign(linkRedirect);
        });
      return;
    }

    loginWithGoogle(googleResult.idToken, googleResult.state).catch(() => {
      // Error is already handled by loginWithGoogle
    });
  }, [loginWithGoogle]);

  const logout = useCallback(async () => {
    try {
      await logoutUser();
    } catch {
      // Ignore logout errors — clear local state regardless
    }
    clearSessionId();
    setUser(null);
  }, []);

  return {
    user,
    loading,
    error,
    isLoggedIn: !!user,
    login,
    loginWithGoogle,
    register,
    logout,
    refresh: checkAuth,
  };
}
