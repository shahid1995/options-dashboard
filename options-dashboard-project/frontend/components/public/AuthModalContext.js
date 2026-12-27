"use client";
import { createContext, useCallback, useContext, useEffect, useState } from "react";
import AuthModal from "./AuthModal";
import { consumePendingMfaChallenge, MFA_REQUIRED_EVENT } from "@/lib/session";

const AuthModalContext = createContext({ open: () => {} });

export function useAuthModal() {
  return useContext(AuthModalContext);
}

export default function AuthModalProvider({ children }) {
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState("signin");
  const [mfaChallenge, setMfaChallenge] = useState(null);

  const openModal = useCallback((nextMode) => {
    // Explicit intent: "signup" opens the Create Account tab; everything else
    // (including a bare click event passed by legacy handlers) opens Sign In.
    setMfaChallenge(null);
    setMode(nextMode === "signup" ? "signup" : "signin");
    setOpen(true);
  }, []);

  const closeModal = useCallback(() => {
    setOpen(false);
    setMfaChallenge(null);
  }, []);

  // F-07: Google sign-in with MFA returns a single-use challenge; open the
  // modal in verification mode when the redirect handler signals it.
  useEffect(() => {
    const openPendingMfa = () => {
      const pending = consumePendingMfaChallenge();
      if (!pending) return;
      setMfaChallenge(pending);
      setMode("mfa");
      setOpen(true);
    };
    openPendingMfa();
    if (typeof window === "undefined") return undefined;
    window.addEventListener(MFA_REQUIRED_EVENT, openPendingMfa);
    return () => window.removeEventListener(MFA_REQUIRED_EVENT, openPendingMfa);
  }, []);

  return (
    <AuthModalContext.Provider value={{ open: openModal }}>
      {children}
      <AuthModal
        open={open}
        mode={mode}
        mfaChallenge={mfaChallenge}
        onClose={closeModal}
      />
    </AuthModalContext.Provider>
  );
}
