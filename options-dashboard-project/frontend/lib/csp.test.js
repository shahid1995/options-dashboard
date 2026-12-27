import { describe, it, expect } from "vitest";
import { buildCsp, DEFAULT_API_URL } from "./csp";

const directives = (csp) =>
  Object.fromEntries(
    csp.split("; ").map((part) => {
      const [name, ...values] = part.split(" ");
      return [name, values.join(" ")];
    })
  );

describe("buildCsp — production", () => {
  const csp = buildCsp({
    nonce: "abc123==",
    apiUrl: "https://api.example.com",
    isDev: false,
  });
  const parsed = directives(csp);

  it("uses a nonce instead of unsafe-inline for scripts", () => {
    expect(parsed["script-src"]).toContain("'nonce-abc123=='");
    expect(parsed["script-src"]).not.toContain("'unsafe-inline'");
  });

  it("never allows unsafe-eval in production", () => {
    expect(parsed["script-src"]).not.toContain("'unsafe-eval'");
  });

  it("narrows script sources to self, nonce, and Google identity", () => {
    const tokens = parsed["script-src"].split(" ");
    expect(tokens.sort()).toEqual(
      ["'self'", "'nonce-abc123=='", "https://accounts.google.com"].sort()
    );
  });

  it("blocks inline script attributes and plugins", () => {
    expect(parsed["script-src-attr"]).toBe("'none'");
    expect(parsed["object-src"]).toBe("'none'");
  });

  it("derives connect-src from the configured API origin", () => {
    expect(parsed["connect-src"]).toContain("https://api.example.com");
    expect(parsed["connect-src"]).toContain("wss://api.example.com");
    expect(parsed["connect-src"]).not.toContain("http://");
  });

  it("keeps style-src inline only for the documented inline-style limitation", () => {
    expect(parsed["style-src"]).toBe("'self' 'unsafe-inline'");
  });

  it("locks down framing, base, form and default sources", () => {
    expect(parsed["default-src"]).toBe("'self'");
    expect(parsed["frame-ancestors"]).toBe("'none'");
    expect(parsed["base-uri"]).toBe("'self'");
    expect(parsed["form-action"]).toBe("'self'");
    expect(parsed["frame-src"]).toBe("https://accounts.google.com");
  });

  it("falls back to the default API URL when none is provided", () => {
    const fallback = directives(buildCsp({ nonce: "n", isDev: false }));
    const origin = new URL(DEFAULT_API_URL).origin;
    expect(fallback["connect-src"]).toContain(origin);
  });
});

describe("buildCsp — development", () => {
  const csp = buildCsp({ nonce: "devnonce", apiUrl: "http://localhost:8000", isDev: true });
  const parsed = directives(csp);

  it("allows unsafe-eval only in development", () => {
    expect(parsed["script-src"]).toContain("'unsafe-eval'");
  });

  it("still never allows unsafe-inline scripts", () => {
    expect(parsed["script-src"]).not.toContain("'unsafe-inline'");
  });

  it("allows the local http/ws API origin in development", () => {
    expect(parsed["connect-src"]).toContain("http://localhost:8000");
    expect(parsed["connect-src"]).toContain("ws://localhost:8000");
  });
});
