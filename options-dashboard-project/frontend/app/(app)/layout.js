"use client";
import Shell from "@/components/Shell";
import { AuthProvider } from "@/lib/useAuth";

export default function AppLayout({ children }) {
  return (
    <AuthProvider>
      <Shell>{children}</Shell>
    </AuthProvider>
  );
}
