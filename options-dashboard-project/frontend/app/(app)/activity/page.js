import { redirect } from "next/navigation";

/**
 * Legacy entry to Paper Desk → Trading Journal.
 *
 * `/activity` is now the Trading Journal subview of Paper Desk. Preserved as a
 * server-side redirect. Reading the request's searchParams keeps this route
 * dynamic, so the redirect runs per request rather than being prerendered as a
 * static page (a static page cannot issue a request-time redirect).
 */
export default function LegacyActivityRedirect({ searchParams }) {
  const params = new URLSearchParams();
  params.set("tab", "journal");
  for (const key of ["symbol", "strategy"]) {
    const value = searchParams?.[key];
    if (typeof value === "string" && value) params.set(key, value);
  }
  redirect(`/paper-desk?${params.toString()}`);
}
