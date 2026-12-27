"use client";
import { useState, useEffect, useCallback } from "react";
import {
  captureSessionFromUrl,
  captureGoogleIdTokenFromUrl,
  consumeGoogleLinkIntent,
  setGoogleLinkResult,
  setPendingMfaChallenge,
  MFA_REQUIRED_EVENT,
} from "./session";
import {
  getStatus,
  getMe,
  logoutUser,
  loginEmail,
  registerEmail,
  loginGoogle,
  linkGoogle,
  verifyMfa,
  clearCsrfToken,
} from "./api";

/**
 * Central auth hook for the StrikeNova frontend.
 *
 * - Checks cookie-backed session validity on mount
 * - Provides login (email), register, logout
 * - Returns an MFA challenge result when the account requires a second factor
 * - Exposes the authenticated user's identity
 * - Never exposes session identifiers or credentials
 */
export function useAuth() {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  // Scrub any legacy OAuth callback fragment on mount (cookie-only transport)
  useEffect(() => {
    captureSessionFromUrl();
  }, []);

  // Check auth status on mount: the backend is authoritative via the cookie.
  const checkAuth = useCallback(async () => {
    try {
      const status = await getStatus();
      if (!status?.logged_in) {
        setUser(null);
        setError(null);
        return;
      }
      const me = await getMe();
      setUser(me);
      setError(null);
    } catch (e) {
      if (e?.response?.status === 401) {
        setUser(null);
        setError(null);
      } else {
        // Transient server/network failure: do NOT sign the user out.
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
      if (result?.mfa_required) {
        return result;
      }
      setUser(result.user || null);
      return result;
    } catch (e) {
      const msg = e?.response?.data?.detail || e.message || "Login failed";
      setError(msg);
      throw new Error(msg);
    }
  }, []);

  const completeMfa = useCallback(async (challengeToken, factors = {}) => {
    setError(null);
    try {
      const result = await verifyMfa(challengeToken, factors);
      setUser(result.user || null);
      return result;
    } catch (e) {
      const msg = e?.response?.data?.detail || e.message || "Verification failed";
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
      if (result?.mfa_required) {
        setPendingMfaChallenge({
          challengeToken: result.challenge_token,
          redirectPath: "/dashboard",
        });
        if (typeof window !== "undefined") {
          window.dispatchEvent(new Event(MFA_REQUIRED_EVENT));
        }
        return result;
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

    loginWithGoogle(googleResult.idToken, googleResult.state)
      .then((result) => {
        if (result?.mfa_required) {
          // The challenge is surfaced in memory via MFA_REQUIRED_EVENT; do not
          // navigate, which would discard the pending challenge.
          return;
        }
      })
      .catch(() => {
        // Error is already handled by loginWithGoogle
      });
  }, [loginWithGoogle]);

  const logout = useCallback(async () => {
    try {
      await logoutUser();
    } catch {
      // Ignore logout errors — clear local state regardless
    }
    clearCsrfToken();
    setUser(null);
  }, []);

  return {
    user,
    loading,
    error,
    isLoggedIn: !!user,
    login,
    completeMfa,
    loginWithGoogle,
    register,
    logout,
    refresh: checkAuth,
  };
}
