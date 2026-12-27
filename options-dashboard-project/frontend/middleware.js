import { NextResponse } from "next/server";
import { buildCsp } from "./lib/csp";

// Per-request CSP nonce: the CSP is emitted here (not as a static header in
// next.config.js) so Next.js can attach the nonce to its inline scripts.
export function middleware(request) {
  const nonce = Buffer.from(crypto.randomUUID()).toString("base64");
  const isDev = process.env.NODE_ENV !== "production";
  const apiUrl = process.env.NEXT_PUBLIC_API_URL || undefined;
  const csp = buildCsp({ nonce, apiUrl, isDev });

  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("content-security-policy", csp);

  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("Content-Security-Policy", csp);
  return response;
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
};
