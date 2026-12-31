// @vitest-environment node
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { resolvePublicSenderOrigin, resolveSenderOrigin } from "./senderOrigin";

const SENDER = "https://options-dashboard-git-feat-authenticated-app-709c15-claude-109a.vercel.app";

beforeEach(() => {
  vi.unstubAllEnvs();
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("shared sender-origin resolver", () => {
  it("resolves a valid HTTPS origin from NEXT_PUBLIC_PUBLIC_APP_URL", () => {
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_APP_URL", SENDER);
    expect(resolvePublicSenderOrigin()).toBe(SENDER);
  });

  it("accepts documented aliases", () => {
    vi.stubEnv("NEXT_PUBLIC_SENDER_URL", "https://sender.example.com");
    expect(resolvePublicSenderOrigin()).toBe("https://sender.example.com");

    vi.unstubAllEnvs();
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_URL", "https://public.example.com");
    expect(resolvePublicSenderOrigin()).toBe("https://public.example.com");
  });

  it("returns null when configuration is missing", () => {
    expect(resolvePublicSenderOrigin()).toBeNull();
  });

  it("rejects HTTP remote origins", () => {
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_APP_URL", "http://example.com");
    expect(resolvePublicSenderOrigin()).toBeNull();
  });

  it("allows localhost HTTP for development", () => {
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_APP_URL", "http://localhost:3000");
    expect(resolvePublicSenderOrigin()).toBe("http://localhost:3000");
  });

  it("rejects credentials / userinfo", () => {
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_APP_URL", "https://user:pass@example.com");
    expect(resolvePublicSenderOrigin()).toBeNull();
  });

  it("rejects paths", () => {
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_APP_URL", "https://example.com/foo");
    expect(resolvePublicSenderOrigin()).toBeNull();
  });

  it("rejects query strings", () => {
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_APP_URL", "https://example.com?x=1");
    expect(resolvePublicSenderOrigin()).toBeNull();
  });

  it("rejects fragments", () => {
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_APP_URL", "https://example.com#frag");
    expect(resolvePublicSenderOrigin()).toBeNull();
  });

  it("normalizes default HTTPS port", () => {
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_APP_URL", "https://example.com:443");
    expect(resolvePublicSenderOrigin()).toBe("https://example.com");
  });

  it("preserves non-default ports", () => {
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_APP_URL", "https://example.com:8443");
    expect(resolvePublicSenderOrigin()).toBe("https://example.com:8443");
  });

  it("validates a provided raw URL", () => {
    expect(resolvePublicSenderOrigin("https://example.com")).toBe("https://example.com");
    expect(resolvePublicSenderOrigin("http://example.com")).toBeNull();
  });

  it("alias resolves identically", () => {
    vi.stubEnv("NEXT_PUBLIC_PUBLIC_APP_URL", SENDER);
    expect(resolveSenderOrigin()).toBe(SENDER);
  });
});
