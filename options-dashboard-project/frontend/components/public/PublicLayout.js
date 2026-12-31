"use client";
import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { PUBLIC_CSS } from "./styles";
import { PUBLIC_DS_CSS } from "./motion";
import PublicHeader from "./PublicHeader";
import PublicFooter from "./PublicFooter";
import AuthModalProvider from "./AuthModalContext";
import { buildSessionHandoffUrl, captureGoogleIdTokenFromUrl, setSessionId } from "@/lib/session";
import { loginGoogle } from "@/lib/api";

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
      loginGoogle(idToken, state)
        .then((data) => {
          if (data?.session_id) {
            setSessionId(data.session_id);
          }
          const appUrl = process.env.NEXT_PUBLIC_APP_URL || "";
          if (data?.session_id && appUrl) {
            // Cross-origin handoff: navigate to the validated return path with
            // the session token first in the fragment. An existing destination
            // fragment is preserved after the token.
            window.location.assign(
              buildSessionHandoffUrl(appUrl, redirectPath || "/dashboard", data.session_id)
            );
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
