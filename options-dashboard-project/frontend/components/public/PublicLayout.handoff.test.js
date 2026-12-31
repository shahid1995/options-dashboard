// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createMounter, stubMatchMedia } from "@/test/appTestUtils";

const h = vi.hoisted(() => ({
  captureResult: null,
  loginResult: { session_id: "sess-123" },
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/",
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("@/components/public/PublicHeader", () => ({ default: () => null }));
vi.mock("@/components/public/PublicFooter", () => ({ default: () => null }));
vi.mock("@/components/public/styles", () => ({ PUBLIC_CSS: "" }));
vi.mock("@/components/public/motion", () => ({ PUBLIC_DS_CSS: "" }));
vi.mock("@/components/public/AuthModalContext", () => ({
  default: ({ children }) => children,
}));
vi.mock("@/lib/session", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    captureGoogleIdTokenFromUrl: vi.fn(() => h.captureResult),
    setSessionId: vi.fn(),
  };
});
vi.mock("@/lib/api", () => ({
  loginGoogle: vi.fn(() => Promise.resolve(h.loginResult)),
}));

import PublicLayout from "./PublicLayout";
import * as session from "@/lib/session";
import * as api from "@/lib/api";

let harness = null;
let assignSpy = null;

async function flushEffects(target = harness) {
  for (let i = 0; i < 6; i += 1) await target.flush();
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  stubMatchMedia(false);
  h.captureResult = null;
  h.loginResult = { session_id: "sess-123" };
  process.env.NEXT_PUBLIC_APP_URL = "https://app.example.test";
  assignSpy = vi.fn();
  vi.stubGlobal("location", { ...window.location, assign: assignSpy });
});

afterEach(() => {
  harness?.unmountAll();
  harness = null;
  document.body.innerHTML = "";
  delete process.env.NEXT_PUBLIC_APP_URL;
  vi.unstubAllGlobals();
});

function mountLayout() {
  harness = createMounter(PublicLayout);
  return harness.mount();
}

describe("PublicLayout Google callback cross-origin handoff", () => {
  it("preserves a destination query string and fragment after the session token", async () => {
    h.captureResult = {
      idToken: "fake-id-token",
      redirectPath: "/market?tab=chain#section",
      state: "signed-state",
    };

    mountLayout();
    await flushEffects();

    expect(api.loginGoogle).toHaveBeenCalledWith("fake-id-token", "signed-state");
    expect(session.setSessionId).toHaveBeenCalledWith("sess-123");
    expect(assignSpy).toHaveBeenCalledWith(
      "https://app.example.test/market?tab=chain#session_id=sess-123#section"
    );
  });

  it("places the session token on a destination without a fragment", async () => {
    h.captureResult = {
      idToken: "fake-id-token",
      redirectPath: "/paper-desk?tab=orders",
      state: "signed-state",
    };

    mountLayout();
    await flushEffects();

    expect(assignSpy).toHaveBeenCalledWith(
      "https://app.example.test/paper-desk?tab=orders#session_id=sess-123"
    );
  });

  it("falls back to /dashboard for an unsafe return destination", async () => {
    h.captureResult = {
      idToken: "fake-id-token",
      redirectPath: "https://evil.example",
      state: "signed-state",
    };

    mountLayout();
    await flushEffects();

    expect(assignSpy).toHaveBeenCalledWith(
      "https://app.example.test/dashboard#session_id=sess-123"
    );
  });
});
