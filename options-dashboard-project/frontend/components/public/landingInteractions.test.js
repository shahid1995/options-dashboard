// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { createRoot } from "react-dom/client";
import { act } from "react-dom/test-utils";

vi.mock("@/lib/ui", async () => {
  const actual = await vi.importActual("@/lib/ui");
  return {
    ...actual,
    useIsMobile: () => globalThis.__LANDING_TEST_MOBILE__ === true,
  };
});
vi.mock("next/navigation", async () => {
  const { navigationMock } = await import("@/test/publicPageTestUtils");
  return navigationMock({ pathname: true });
});
vi.mock("@/lib/api", () => ({
  loginUrl: () => "/api/auth/upstox/login",
  registerEmail: vi.fn(() => Promise.resolve({})),
  loginEmail: vi.fn(() => Promise.resolve({ ok: true, csrf_token: "csrf-token", user: { user_id: "u1" } })),
  loginGoogle: vi.fn(() => Promise.resolve({})),
  getGoogleState: vi.fn(() => Promise.resolve({ state: "state", nonce: "nonce" })),
  resendVerification: vi.fn(() => Promise.resolve({})),
  requestClaim: vi.fn(() => Promise.resolve({})),
  forgotPassword: vi.fn(() => Promise.resolve({})),
  verifyMfa: vi.fn(() => Promise.resolve({})),
}));
vi.mock("@/lib/session", () => ({
  captureGoogleIdTokenFromUrl: vi.fn(() => null),
  consumeGoogleLinkIntent: vi.fn(() => null),
  setGoogleLinkResult: vi.fn(),
  setPendingMfaChallenge: vi.fn(),
  consumePendingMfaChallenge: vi.fn(() => null),
  MFA_REQUIRED_EVENT: "striknova:mfa-required",
}));

import AuthModal from "./AuthModal";
import AuthModalProvider from "./AuthModalContext";
import PublicHeader from "./PublicHeader";
import PublicFooter from "./PublicFooter";
import WorkflowTabs from "./WorkflowTabs";
import HomePage from "@/app/(public)/page";
import AboutClientPage from "@/app/(public)/about/ClientPage";
import PaperTradingClientPage from "@/app/(public)/paper-trading/ClientPage";

const mounted = [];

function mount(element) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(element);
  });
  const app = {
    container,
    root,
    get: (id) => container.querySelector(`[data-testid="${id}"]`),
    byId: (id) => container.querySelector(`#${id}`),
    all: (selector) => Array.from(container.querySelectorAll(selector)),
  };
  mounted.push(app);
  return app;
}

function click(el) {
  expect(el, "expected an element to click").toBeTruthy();
  act(() => {
    el.click();
  });
}

function focus(el) {
  expect(el, "expected an element to focus").toBeTruthy();
  act(() => {
    el.focus();
  });
}

function pressKey(target, key, options = {}) {
  act(() => {
    target.dispatchEvent(
      new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true, ...options })
    );
  });
}

function expectModalOpen(app, mode) {
  expect(app.get("auth-modal-panel")).toBeTruthy();
  if (mode === "signup") {
    expect(app.get("auth-tab-signup").getAttribute("aria-selected")).toBe("true");
    expect(app.get("auth-tab-signin").getAttribute("aria-selected")).toBe("false");
    expect(app.byId("auth-modal-title").textContent).toBe("Create your account");
    expect(app.byId("auth-display-name")).toBeTruthy();
  } else {
    expect(app.get("auth-tab-signin").getAttribute("aria-selected")).toBe("true");
    expect(app.get("auth-tab-signup").getAttribute("aria-selected")).toBe("false");
    expect(app.byId("auth-modal-title").textContent).toBe("Welcome back");
    expect(app.byId("auth-display-name")).toBeFalsy();
  }
}

function expectModalClosed(app) {
  expect(app.get("auth-modal-panel")).toBeFalsy();
}

function closeViaButton(app) {
  click(app.get("auth-modal-close"));
  expectModalClosed(app);
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  globalThis.__LANDING_TEST_MOBILE__ = false;
});

afterEach(() => {
  while (mounted.length) {
    const app = mounted.pop();
    act(() => {
      app.root.unmount();
    });
    app.container.remove();
  }
  document.body.innerHTML = "";
  delete globalThis.__LANDING_TEST_MOBILE__;
});

describe("Auth entry points — requested tab intent (Workstream 2)", () => {
  it("header Log in opens Sign In and header Get Started opens Create Account, resetting on reopen", () => {
    const app = mount(
      <AuthModalProvider>
        <PublicHeader />
      </AuthModalProvider>
    );

    click(app.get("header-login-btn"));
    expectModalOpen(app, "signin");

    // Switch inside the modal, close, and reopen via Log in: must reset to Sign In.
    click(app.get("auth-tab-signup"));
    expectModalOpen(app, "signup");
    closeViaButton(app);
    click(app.get("header-login-btn"));
    expectModalOpen(app, "signin");

    // Closed by Escape, then Get Started must request Create Account.
    pressKey(document, "Escape");
    expectModalClosed(app);
    click(app.get("header-get-started-btn"));
    expectModalOpen(app, "signup");
    closeViaButton(app);
    expectModalClosed(app);
  });

  it("mobile header Log in and Get Started open the requested tab and close the menu", () => {
    globalThis.__LANDING_TEST_MOBILE__ = true;
    const app = mount(
      <AuthModalProvider>
        <PublicHeader />
      </AuthModalProvider>
    );

    click(app.get("mobile-nav-toggle"));
    expect(app.get("mobile-nav-toggle").getAttribute("aria-expanded")).toBe("true");
    click(app.get("mobile-login-btn"));
    expectModalOpen(app, "signin");
    expect(app.get("mobile-nav-toggle").getAttribute("aria-expanded")).toBe("false");

    closeViaButton(app);
    click(app.get("mobile-nav-toggle"));
    click(app.get("mobile-get-started-btn"));
    expectModalOpen(app, "signup");
  });

  it("footer Log in opens Sign In and footer Get Started opens Create Account", () => {
    const app = mount(
      <AuthModalProvider>
        <PublicFooter />
      </AuthModalProvider>
    );

    click(app.get("footer-login-btn"));
    expectModalOpen(app, "signin");
    closeViaButton(app);

    click(app.get("footer-get-started-btn"));
    expectModalOpen(app, "signup");
    closeViaButton(app);

    // Reopen via Log in after Create Account: must not stay on Create Account.
    click(app.get("footer-login-btn"));
    expectModalOpen(app, "signin");
  });

  it("homepage hero Create Account opens Create Account", () => {
    const app = mount(
      <AuthModalProvider>
        <HomePage />
      </AuthModalProvider>
    );

    click(app.get("hero-create-account"));
    expectModalOpen(app, "signup");

    closeViaButton(app);
    expectModalClosed(app);
  });

  it("about page Get Started CTA opens Create Account", () => {
    const app = mount(
      <AuthModalProvider>
        <AboutClientPage />
      </AuthModalProvider>
    );

    click(app.get("cta-primary-button"));
    expectModalOpen(app, "signup");
  });

  it("paper-trading hero and bottom CTAs open Create Account", () => {
    const app = mount(
      <AuthModalProvider>
        <PaperTradingClientPage />
      </AuthModalProvider>
    );

    click(app.get("hero-cta-primary"));
    expectModalOpen(app, "signup");
    closeViaButton(app);

    click(app.get("cta-primary"));
    expectModalOpen(app, "signup");
  });

  it("returns focus to the triggering control after Escape and reopens with requested intent", () => {
    const app = mount(
      <AuthModalProvider>
        <PublicHeader />
      </AuthModalProvider>
    );
    const trigger = app.get("header-get-started-btn");
    focus(trigger);
    click(trigger);
    expectModalOpen(app, "signup");
    expect(document.activeElement).toBe(app.get("auth-tab-signup"));

    pressKey(document, "Escape");
    expectModalClosed(app);
    expect(document.activeElement).toBe(trigger);

    // Reopen via the same trigger: fresh Create Account state.
    click(trigger);
    expectModalOpen(app, "signup");
  });
});

describe("AuthModal — dialog accessibility and keyboard behavior (Workstream 4)", () => {
  it("labels the dialog, focuses the requested tab, dismisses on Escape and restores focus", () => {
    const outside = document.createElement("button");
    outside.textContent = "Outside control";
    document.body.appendChild(outside);
    focus(outside);

    const onClose = vi.fn();
    const app = mount(<AuthModal open={true} mode="signup" onClose={onClose} />);

    const dialog = app.container.querySelector('[role="dialog"]');
    expect(dialog.getAttribute("aria-modal")).toBe("true");
    expect(dialog.getAttribute("aria-labelledby")).toBe("auth-modal-title");
    expect(app.byId("auth-modal-title").textContent).toBe("Create your account");
    expect(document.activeElement).toBe(app.get("auth-tab-signup"));
    expect(app.get("auth-tab-signup").getAttribute("tabindex")).toBe("0");
    expect(app.get("auth-tab-signin").getAttribute("tabindex")).toBe("-1");

    pressKey(document, "Escape");
    expect(onClose).toHaveBeenCalledTimes(1);

    act(() => {
      app.root.render(<AuthModal open={false} mode="signup" onClose={onClose} />);
    });
    expect(document.activeElement).toBe(outside);
    outside.remove();
  });

  it("traps Tab and Shift+Tab inside the auth dialog", () => {
    const app = mount(<AuthModal open={true} mode="signin" onClose={vi.fn()} />);
    const panel = app.get("auth-modal-panel");
    const focusables = Array.from(
      panel.querySelectorAll(
        'a[href],button:not([disabled]):not([tabindex="-1"]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])'
      )
    );
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    expect(first).toBe(app.get("auth-modal-close"));
    expect(last).toBe(app.get("auth-upstox-btn"));

    focus(last);
    pressKey(last, "Tab");
    expect(document.activeElement).toBe(first);

    focus(first);
    pressKey(first, "Tab", { shiftKey: true });
    expect(document.activeElement).toBe(last);
  });

  it("pulls focus back into the dialog when focus attempts to leave", () => {
    const outside = document.createElement("button");
    document.body.appendChild(outside);
    const app = mount(<AuthModal open={true} mode="signin" onClose={vi.fn()} />);

    focus(outside);
    expect(document.activeElement).toBe(app.get("auth-modal-close"));
    outside.remove();
  });

  it("supports Arrow/Home/End navigation with roving tabindex and linked tabpanel", () => {
    const app = mount(<AuthModal open={true} mode="signin" onClose={vi.fn()} />);
    const signin = app.get("auth-tab-signin");
    const signup = app.get("auth-tab-signup");

    expect(document.activeElement).toBe(signin);
    expect(signin.getAttribute("aria-controls")).toBe("auth-modal-panel");
    expect(signup.getAttribute("aria-controls")).toBe("auth-modal-panel");

    pressKey(signin, "ArrowRight");
    expect(signup.getAttribute("aria-selected")).toBe("true");
    expect(signin.getAttribute("aria-selected")).toBe("false");
    expect(signup.getAttribute("tabindex")).toBe("0");
    expect(signin.getAttribute("tabindex")).toBe("-1");
    expect(document.activeElement).toBe(signup);
    expect(app.byId("auth-modal-title").textContent).toBe("Create your account");
    expect(app.byId("auth-modal-panel").getAttribute("aria-labelledby")).toBe("auth-modal-tab-signup");

    pressKey(signup, "ArrowLeft");
    expect(signin.getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(signin);

    pressKey(signin, "End");
    expect(signup.getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(signup);

    pressKey(signup, "Home");
    expect(signin.getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(signin);
  });
});

describe("WorkflowTabs — orientation, roving focus and ARIA relationships (Workstream 4)", () => {
  const STEPS = [
    { id: "one", number: "01", label: "ONE", sublabel: "First", content: <div data-testid="panel-one">Panel one</div> },
    { id: "two", number: "02", label: "TWO", sublabel: "Second", content: <div data-testid="panel-two">Panel two</div> },
    { id: "three", number: "03", label: "THREE", sublabel: "Third", content: <div data-testid="panel-three">Panel three</div> },
  ];

  const getTabs = (app) => app.all('[role="tab"]');

  // Verifies, for every tablist, that each tab's aria-controls target exists,
  // is a tabpanel labelled by that tab, and that only the selected tab's panel
  // is exposed.
  function expectTabPanelSync(app) {
    const tablists = app.all('[role="tablist"]');
    expect(tablists.length).toBeGreaterThan(0);
    const panelIds = new Set();
    for (const tablist of tablists) {
      const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
      expect(tabs.length).toBeGreaterThan(0);
      const selectedTabs = tabs.filter((tab) => tab.getAttribute("aria-selected") === "true");
      expect(selectedTabs).toHaveLength(1);
      for (const tab of tabs) {
        const targetId = tab.getAttribute("aria-controls");
        expect(targetId, `tab ${tab.id} must expose aria-controls`).toBeTruthy();
        const panel = app.byId(targetId);
        expect(panel, `aria-controls target ${targetId} must exist`).toBeTruthy();
        expect(panel.getAttribute("role")).toBe("tabpanel");
        expect(panel.getAttribute("aria-labelledby")).toBe(tab.id);
        panelIds.add(panel.id);
        if (tab === selectedTabs[0]) {
          expect(panel.hidden).toBe(false);
          expect(panel.getAttribute("tabindex")).toBe("0");
        } else {
          expect(panel.hidden).toBe(true);
          expect(panel.getAttribute("tabindex")).toBe("-1");
        }
      }
    }
    expect(panelIds.size).toBe(app.all('[role="tabpanel"]').length);
  }

  it("uses horizontal orientation and wraps ArrowRight/ArrowLeft with Home/End", () => {
    const app = mount(<WorkflowTabs steps={STEPS} defaultStep="one" ariaLabel="Workflow" />);
    const tablist = app.container.querySelector('[role="tablist"]');
    const tabs = getTabs(app);

    expect(tablist.getAttribute("aria-orientation")).toBe("horizontal");
    expect(tablist.getAttribute("aria-label")).toBe("Workflow");
    expect(tabs).toHaveLength(3);
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
    expect(tabs[0].getAttribute("tabindex")).toBe("0");
    expect(tabs[1].getAttribute("tabindex")).toBe("-1");
    expect(tabs[2].getAttribute("tabindex")).toBe("-1");
    expect(tabs[0].getAttribute("aria-controls")).toBe("tabpanel-one");
    expect(app.byId("tabpanel-one").getAttribute("aria-labelledby")).toBe("tab-one");
    expect(app.byId("tabpanel-one").getAttribute("tabindex")).toBe("0");
    expect(app.get("panel-one")).toBeTruthy();
    expectTabPanelSync(app);

    focus(tabs[0]);
    pressKey(tabs[0], "ArrowRight");
    expect(tabs[1].getAttribute("aria-selected")).toBe("true");
    expect(tabs[1].getAttribute("tabindex")).toBe("0");
    expect(tabs[0].getAttribute("tabindex")).toBe("-1");
    expect(document.activeElement).toBe(tabs[1]);
    expect(app.byId("tabpanel-two").getAttribute("aria-labelledby")).toBe("tab-two");
    expect(app.get("panel-two")).toBeTruthy();
    expectTabPanelSync(app);

    pressKey(tabs[1], "ArrowLeft");
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(tabs[0]);
    expectTabPanelSync(app);

    // ArrowLeft from the first tab wraps to the last.
    pressKey(tabs[0], "ArrowLeft");
    expect(tabs[2].getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(tabs[2]);
    expectTabPanelSync(app);

    pressKey(tabs[2], "Home");
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(tabs[0]);
    expectTabPanelSync(app);

    pressKey(tabs[0], "End");
    expect(tabs[2].getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(tabs[2]);
    expectTabPanelSync(app);

    // Vertical-only arrow keys do nothing in horizontal orientation.
    pressKey(tabs[2], "ArrowDown");
    expect(tabs[2].getAttribute("aria-selected")).toBe("true");

    click(tabs[1]);
    expect(tabs[1].getAttribute("aria-selected")).toBe("true");
    expect(app.get("panel-two")).toBeTruthy();
    expectTabPanelSync(app);
  });

  it("uses vertical orientation with ArrowUp/ArrowDown on mobile", () => {
    globalThis.__LANDING_TEST_MOBILE__ = true;
    const app = mount(<WorkflowTabs steps={STEPS} defaultStep="one" ariaLabel="Workflow" />);
    const tablist = app.container.querySelector('[role="tablist"]');
    const tabs = getTabs(app);

    expect(tablist.getAttribute("aria-orientation")).toBe("vertical");
    expectTabPanelSync(app);
    focus(tabs[0]);
    pressKey(tabs[0], "ArrowDown");
    expect(tabs[1].getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(tabs[1]);
    expectTabPanelSync(app);

    pressKey(tabs[1], "ArrowUp");
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(tabs[0]);
    expectTabPanelSync(app);

    // ArrowDown wraps from the last back to the first.
    pressKey(tabs[0], "ArrowUp");
    expect(tabs[2].getAttribute("aria-selected")).toBe("true");
    pressKey(tabs[2], "ArrowDown");
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
    expectTabPanelSync(app);

    pressKey(tabs[0], "End");
    expect(tabs[2].getAttribute("aria-selected")).toBe("true");
    expectTabPanelSync(app);
    pressKey(tabs[2], "Home");
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
    expectTabPanelSync(app);

    // Horizontal-only arrows do nothing in vertical orientation.
    pressKey(tabs[0], "ArrowRight");
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
  });

  it("keeps every homepage tab's aria-controls target mounted before and after switches in both workflows", () => {
    const app = mount(
      <AuthModalProvider>
        <HomePage />
      </AuthModalProvider>
    );
    const tabs = getTabs(app);
    expect(tabs).toHaveLength(8);
    expect(app.all('[role="tablist"]')).toHaveLength(2);
    expectTabPanelSync(app);

    for (const id of [
      "tabpanel-market",
      "tabpanel-strategy",
      "tabpanel-payoff",
      "tabpanel-risk",
      "tabpanel-decision",
      "tabpanel-execution",
      "tabpanel-management",
      "tabpanel-review",
    ]) {
      expect(app.byId(id), `missing homepage tabpanel ${id}`).toBeTruthy();
    }

    click(app.byId("tab-payoff"));
    expect(app.byId("tab-payoff").getAttribute("aria-selected")).toBe("true");
    expectTabPanelSync(app);

    click(app.byId("tab-review"));
    expect(app.byId("tab-review").getAttribute("aria-selected")).toBe("true");
    expectTabPanelSync(app);

    focus(app.byId("tab-review"));
    pressKey(app.byId("tab-review"), "Home");
    expect(app.byId("tab-decision").getAttribute("aria-selected")).toBe("true");
    expectTabPanelSync(app);
  });
});
