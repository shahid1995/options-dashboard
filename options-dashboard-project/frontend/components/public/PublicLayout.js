"use client";
import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { PUBLIC_CSS } from "./styles";
import { PUBLIC_DS_CSS } from "./motion";
import PublicHeader from "./PublicHeader";
import PublicFooter from "./PublicFooter";
import AuthModalProvider from "./AuthModalContext";
import {
  captureGoogleIdTokenFromUrl,
  consumeGoogleLinkIntent,
  setGoogleLinkResult,
  setPendingMfaChallenge,
  safeRedirectPath,
  MFA_REQUIRED_EVENT,
} from "@/lib/session";
import { linkGoogle, loginGoogle } from "@/lib/api";

/**
 * Handles Google OAuth redirect callback on public pages.
 * When Google redirects back with #id_token=..., this component
 * sends it to the backend and redirects to the authenticated app.
 * Sessions are cookie-only: no session identifier is ever placed in the URL.
 */
function GoogleRedirectHandler() {
  const router = useRouter();

  useEffect(() => {
    const result = captureGoogleIdTokenFromUrl();
    if (!result) return;

    const { idToken, redirectPath, state } = result;
    const destination = redirectPath || "/dashboard";
    const linkRedirect = consumeGoogleLinkIntent();
    if (linkRedirect) {
      // F-01: authenticated Google linking (signed-in user). The backend
      // requires the existing cookie session (plus CSRF) and a verified
      // matching email, with browser-bound OAuth state.
      linkGoogle(idToken, state)
        .then(() => {
          setGoogleLinkResult({ success: true, message: "Google account linked." });
          router.push(linkRedirect);
        })
        .catch((err) => {
          const msg =
            err?.response?.data?.detail || err.message || "Google link failed. Please try again.";
          setGoogleLinkResult({ success: false, message: msg });
          router.push(linkRedirect);
        });
      return;
    }
    loginGoogle(idToken, state)
      .then((data) => {
        if (data?.mfa_required) {
          // F-07: account requires a second factor. Keep the single-use
          // challenge briefly in memory and let the auth modal open.
          setPendingMfaChallenge({
            challengeToken: data.challenge_token,
            redirectPath: destination,
          });
          if (typeof window !== "undefined") {
            window.dispatchEvent(new Event(MFA_REQUIRED_EVENT));
          }
          return;
        }
        const appUrl = (process.env.NEXT_PUBLIC_APP_URL || "").replace(/\/$/, "");
        if (appUrl) {
          window.location.assign(`${appUrl}${safeRedirectPath(destination)}`);
        } else {
          router.push(safeRedirectPath(destination));
        }
      })
      .catch((err) => {
        console.error("Google login failed:", err);
        // Stay on the page — user can try again
      });
  }, [router]);

  return null;
}

export default function PublicLayout({ children }) {
  return (
    <AuthModalProvider>
      <GoogleRedirectHandler />
      <div style={{ minHeight: "100vh", display: "flex", flexDirection: "column" }}>
        <style dangerouslySetInnerHTML={{ __html: PUBLIC_CSS }} />
        <style dangerouslySetInnerHTML={{ __html: PUBLIC_DS_CSS }} />
        <PublicHeader />
        <main style={{ flex: 1 }}>{children}</main>
        <PublicFooter />
      </div>
    </AuthModalProvider>
  );
}
