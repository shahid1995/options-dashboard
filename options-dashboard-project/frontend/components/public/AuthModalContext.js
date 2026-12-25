"use client";
import { createContext, useCallback, useContext, useState } from "react";
import AuthModal from "./AuthModal";

const AuthModalContext = createContext({ open: () => {} });

export function useAuthModal() {
  return useContext(AuthModalContext);
}

export default function AuthModalProvider({ children }) {
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState("signin");

  const openModal = useCallback((nextMode) => {
    // Explicit intent: "signup" opens the Create Account tab; everything else
    // (including a bare click event passed by legacy handlers) opens Sign In.
    setMode(nextMode === "signup" ? "signup" : "signin");
    setOpen(true);
  }, []);
  const closeModal = useCallback(() => setOpen(false), []);

  return (
    <AuthModalContext.Provider value={{ open: openModal }}>
      {children}
      <AuthModal open={open} mode={mode} onClose={closeModal} />
    </AuthModalContext.Provider>
  );
}
