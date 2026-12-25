import { describe, it, expect } from "vitest";
import { SYMBOLS } from "@/lib/ui";
import {
  SUPPORTED_INDICES_LIST,
  SUPPORTED_INDICES_COPY,
  DATA_SOURCE_NOTE,
  DATA_TRANSPARENCY,
} from "./landingCopy";

describe("landingCopy — shared landing compliance copy", () => {
  it("builds the supported-index list from canonical SYMBOLS", () => {
    expect(SUPPORTED_INDICES_LIST).toBe(
      `${SYMBOLS.slice(0, -1).join(", ")} and ${SYMBOLS[SYMBOLS.length - 1]}`
    );
    expect(SUPPORTED_INDICES_COPY).toBe(`NSE and BSE index options — ${SUPPORTED_INDICES_LIST}`);
  });

  it("composes the hero transparency line from the shared data-source note", () => {
    expect(DATA_TRANSPARENCY).toBe(`Built for ${SUPPORTED_INDICES_COPY}. ${DATA_SOURCE_NOTE}`);
  });
});
