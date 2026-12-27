import { describe, it, expect, vi, afterEach } from "vitest";

vi.mock("next/server", () => ({
  NextResponse: {
    next: () => ({ headers: new Headers() }),
  },
}));

import { middleware } from "./middleware";

describe("middleware CSP", () => {
  const originalApiUrl = process.env.NEXT_PUBLIC_API_URL;

  afterEach(() => {
    if (originalApiUrl === undefined) delete process.env.NEXT_PUBLIC_API_URL;
    else process.env.NEXT_PUBLIC_API_URL = originalApiUrl;
  });

  it("derives connect-src from NEXT_PUBLIC_API_URL and sets a script nonce", () => {
    process.env.NEXT_PUBLIC_API_URL = "https://sandbox.example.com:8443";
    const response = middleware({ headers: new Headers() });
    const csp = response.headers.get("Content-Security-Policy");

    expect(csp).toContain(
      "connect-src 'self' https://sandbox.example.com:8443 wss://sandbox.example.com:8443 https://accounts.google.com"
    );
    expect(csp).toContain("script-src 'self' 'nonce-");
    expect(csp).not.toMatch(/script-src[^;]*'unsafe-inline'/);
  });
});
