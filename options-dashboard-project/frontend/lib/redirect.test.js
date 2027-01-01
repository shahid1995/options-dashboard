import { describe, it, expect } from "vitest";
import {
  DEFAULT_NEXT_PATH,
  buildLoginPath,
  isSafeNextPath,
  sanitizeNextPath,
} from "./redirect";

describe("safe return-path validation", () => {
  it("accepts same-origin absolute paths with queries", () => {
    expect(isSafeNextPath("/dashboard")).toBe(true);
    expect(isSafeNextPath("/market?tab=chain&symbol=NIFTY")).toBe(true);
    expect(isSafeNextPath("/paper-desk?tab=orders")).toBe(true);
    expect(isSafeNextPath("/settings")).toBe(true);
    expect(isSafeNextPath("/market?tab=chain#section")).toBe(true);
    expect(isSafeNextPath("/market?symbol=NIFTY&tab=chain#overview")).toBe(true);
  });

  it("rejects external URLs, protocol-relative URLs, and schemes", () => {
    expect(isSafeNextPath("https://evil.example")).toBe(false);
    expect(isSafeNextPath("http://evil.example/dashboard")).toBe(false);
    expect(isSafeNextPath("//evil.example")).toBe(false);
    expect(isSafeNextPath("javascript:alert(1)")).toBe(false);
    expect(isSafeNextPath("data:text/html,hi")).toBe(false);
  });

  it("rejects backslashes, control characters, and encoded bypass variants", () => {
    expect(isSafeNextPath("/\\evil.example")).toBe(false);
    expect(isSafeNextPath("/%5Cevil.example")).toBe(false);
    expect(isSafeNextPath("/%2F%2Fevil.example")).toBe(false);
    expect(isSafeNextPath("%2F%2Fevil.example")).toBe(false);
    expect(isSafeNextPath("%252F%252Fevil.example")).toBe(false);
    expect(isSafeNextPath("/market\t?tab=chain")).toBe(false);
    expect(isSafeNextPath("/market\r\n/evil")).toBe(false);
  });

  it("rejects dot-segment variants that can normalize to another path", () => {
    expect(isSafeNextPath("/./login")).toBe(false);
    expect(isSafeNextPath("/..//evil.example")).toBe(false);
    expect(isSafeNextPath("/%2e%2e//evil.example")).toBe(false);
    expect(isSafeNextPath("/market/../login")).toBe(false);
  });

  it("rejects the login route itself to prevent redirect loops", () => {
    expect(isSafeNextPath("/login")).toBe(false);
    expect(isSafeNextPath("/login?next=/dashboard")).toBe(false);
  });

  it("rejects empty, whitespace-wrapped, and non-string values", () => {
    expect(isSafeNextPath("")).toBe(false);
    expect(isSafeNextPath(null)).toBe(false);
    expect(isSafeNextPath(undefined)).toBe(false);
    expect(isSafeNextPath(123)).toBe(false);
    expect(isSafeNextPath(" /dashboard")).toBe(false);
    expect(isSafeNextPath("/dashboard ")).toBe(false);
    expect(isSafeNextPath("/dashboard%20")).toBe(false);
  });

  it("fails closed for malformed percent-encoding", () => {
    expect(isSafeNextPath("/%zz")).toBe(false);
    expect(isSafeNextPath("/%E0%A4%A")).toBe(false);
  });

  it("falls back to /dashboard for unsafe values", () => {
    expect(sanitizeNextPath("//evil.example")).toBe(DEFAULT_NEXT_PATH);
    expect(sanitizeNextPath("https://evil.example")).toBe(DEFAULT_NEXT_PATH);
    expect(sanitizeNextPath(null)).toBe(DEFAULT_NEXT_PATH);
    expect(sanitizeNextPath("/market?tab=chain")).toBe("/market?tab=chain");
  });

  it("builds a login path with a validated encoded next value", () => {
    expect(buildLoginPath("/market?tab=chain&symbol=NIFTY")).toBe(
      "/login?next=%2Fmarket%3Ftab%3Dchain%26symbol%3DNIFTY"
    );
    expect(buildLoginPath("//evil.example")).toBe("/login?next=%2Fdashboard");
    expect(buildLoginPath("/gex", "expired")).toBe(
      "/login?next=%2Fgex&reason=expired"
    );
  });
});
