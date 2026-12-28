import { redirect } from "next/navigation";

/**
 * Legacy entry to Paper Desk → Orders.
 *
 * `/orders` is now a subview of Paper Desk. Preserved as a server-side redirect
 * so existing links keep working, forwarding status/filter query parameters.
 */
export default function LegacyOrdersRedirect({ searchParams }) {
  const params = new URLSearchParams();
  params.set("tab", "orders");
  for (const key of ["status", "symbol", "action", "option_type", "kind"]) {
    const value = searchParams?.[key];
    if (typeof value === "string" && value) params.set(key, value);
  }
  redirect(`/paper-desk?${params.toString()}`);
}
