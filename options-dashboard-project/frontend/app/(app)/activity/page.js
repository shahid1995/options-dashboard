import { redirect } from "next/navigation";

/**
 * Legacy entry to Paper Desk → Trading Journal.
 *
 * `/activity` is now the Trading Journal subview of Paper Desk. Preserved as a
 * server-side redirect.
 */
export default function LegacyActivityRedirect() {
  redirect("/paper-desk?tab=journal");
}
