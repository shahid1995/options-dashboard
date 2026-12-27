"use client";
import Shell from "@/components/Shell";
import AuthModalProvider from "@/components/public/AuthModalContext";

export default function AppLayout({ children }) {
  return (
    <AuthModalProvider>
      <Shell>{children}</Shell>
    </AuthModalProvider>
  );
}
