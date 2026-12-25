// =============================================================================
// StrikeNova Landing — Shared compliance copy
// =============================================================================
// Derived from the canonical SYMBOLS list in `@/lib/ui` so the supported-index
// claim, the hero transparency line and the Evidence & Trust disclaimer cannot
// drift apart.
// =============================================================================

import { SYMBOLS } from "@/lib/ui";

export const SUPPORTED_INDICES_LIST = `${SYMBOLS.slice(0, -1).join(", ")} and ${SYMBOLS[SYMBOLS.length - 1]}`;

export const SUPPORTED_INDICES_COPY = `NSE and BSE index options — ${SUPPORTED_INDICES_LIST}`;

export const DATA_SOURCE_NOTE =
  "Market data is sourced through Upstox and depends on your broker connection and data availability.";

export const DATA_TRANSPARENCY = `Built for ${SUPPORTED_INDICES_COPY}. ${DATA_SOURCE_NOTE}`;
