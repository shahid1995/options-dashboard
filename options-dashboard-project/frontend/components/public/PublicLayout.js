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
  setSessionId,
} from "@/lib/session";
import { linkGoogle, loginGoogle } from "@/lib/api";

/**
 * Handles Google OAuth redirect callback on public pages.
 * When Google redirects back with #id_token=..., this component
 * sends it to the backend and redirects to the authenticated app.
 */
function GoogleRedirectHandler() {
  const router = useRouter();

  useEffect(() => {
    const result = captureGoogleIdTokenFromUrl();
    if (result) {
      const { idToken, redirectPath, state } = result;
      const linkRedirect = consumeGoogleLinkIntent();
      if (linkRedirect) {
        // F-01: authenticated Google linking (signed-in user). The backend
        // requires the existing session header and a verified matching email.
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
          if (data?.session_id) {
            setSessionId(data.session_id);
          }
          const appUrl = process.env.NEXT_PUBLIC_APP_URL || "";
          if (data?.session_id && appUrl) {
            // Cross-origin handoff: navigate to authenticated app with session in fragment
            window.location.assign(`${appUrl}/dashboard#session_id=${encodeURIComponent(data.session_id)}`);
          } else {
            // Fallback: same-origin navigation
            router.push(redirectPath || "/dashboard");
          }
        })
        .catch((err) => {
          console.error("Google login failed:", err);
          // Stay on the page — user can try again
        });
    }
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
