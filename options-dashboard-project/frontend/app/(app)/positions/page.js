import { redirect } from "next/navigation";

/**
 * Legacy entry to Paper Desk → Positions.
 *
 * `/positions` is now a subview of Paper Desk. The route is preserved as a
 * server-side redirect so existing links and bookmarks keep working. Query
 * parameters are forwarded where present.
 */
export default function LegacyPositionsRedirect({ searchParams }) {
  const params = new URLSearchParams();
  params.set("tab", "positions");
  for (const key of ["status", "symbol", "strategy"]) {
    const value = searchParams?.[key];
    if (typeof value === "string" && value) params.set(key, value);
  }
  redirect(`/paper-desk?${params.toString()}`);
}
