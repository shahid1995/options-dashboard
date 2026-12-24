// @vitest-environment jsdom
/**
 * Interactive resend-lifecycle regressions for AuthModal (PR #203 F-03).
 *
 * These render the real component in a DOM and observe the observable UI:
 * the resend control stays mounted while a request is in flight, repeated
 * clicks dispatch one request, failures (network / provider / 429) keep a
 * retryable generic control, success copy never claims delivery, and the
 * pending-verification panel + email survive closing and reopening the
 * mounted modal.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  cleanup,
  act,
} from "@testing-library/react";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

vi.mock("@/lib/api", () => ({
  loginUrl: (broker = "UPSTOX") => `/auth/login?broker=${broker}`,
  registerAccount: vi.fn(),
  registerEmail: vi.fn(),
  resendVerification: vi.fn(),
  forgotPassword: vi.fn(),
  loginEmail: vi.fn(),
  getGoogleState: vi.fn(),
}));

vi.mock("@/lib/backendReadiness", () => ({
  ensureBackendReady: vi.fn().mockResolvedValue(undefined),
  isAbortError: () => false,
  READINESS_MESSAGES: { waking: "Waking server…" },
}));

import { registerAccount, resendVerification } from "@/lib/api";
import AuthModal from "./AuthModal";

const PENDING_EMAIL = "pending@example.com";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function renderModal(overrides = {}) {
  const props = {
    open: true,
    onClose: vi.fn(),
    onAuth: vi.fn(),
    ...overrides,
  };
  const utils = render(React.createElement(AuthModal, props));
  return {
    ...utils,
    rerenderWith: (next) =>
      utils.rerender(
        React.createElement(AuthModal, { ...props, ...next })
      ),
  };
}

function getResendButton() {
  return screen.getByTestId("auth-resend-verification");
}

async function registerPendingAccount(email = PENDING_EMAIL) {
  fireEvent.click(screen.getByTestId("auth-tab-signup"));
  fireEvent.change(document.getElementById("auth-display-name"), {
    target: { value: "Pending User" },
  });
  fireEvent.change(document.getElementById("auth-email"), {
    target: { value: email },
  });
  fireEvent.change(document.getElementById("auth-password"), {
    target: { value: "Sup3rSecret!" },
  });
  registerAccount.mockResolvedValueOnce({
    ok: true,
    message:
      "If this address needs verification, check your inbox for a verification link. You can request a new link if it does not arrive.",
  });
  fireEvent.click(screen.getByTestId("auth-submit"));
  await waitFor(() =>
    expect(screen.getByTestId("auth-verification-required")).toBeTruthy()
  );
  expect(screen.getByTestId("auth-verification-required").textContent).toContain(
    email
  );
}

function rejectWithStatus(status) {
  const error = new Error("request failed");
  if (status !== undefined) {
    error.response = { status, data: {} };
  }
  return error;
}

beforeEach(() => {
  registerAccount.mockReset();
  resendVerification.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("AuthModal — resend verification lifecycle", () => {
  it("keeps the control visible and disabled while loading, then shows neutral success", async () => {
    renderModal();
    await registerPendingAccount();

    const pending = deferred();
    resendVerification.mockReturnValueOnce(pending.promise);

    const button = getResendButton();
    expect(button.textContent).toBe("Resend verification email");
    fireEvent.click(button);

    // Loading: the button is still mounted, disabled, and announces progress.
    const loadingButton = getResendButton();
    expect(loadingButton).toBeTruthy();
    expect(loadingButton.disabled).toBe(true);
    expect(loadingButton.getAttribute("aria-busy")).toBe("true");
    expect(loadingButton.textContent).toBe("Requesting new link…");
    const loadingStatus = screen.getByTestId("auth-resend-status");
    expect(loadingStatus.getAttribute("role")).toBe("status");
    expect(loadingStatus.getAttribute("aria-live")).toBe("polite");
    expect(loadingStatus.textContent).toContain("Requesting a new verification link");

    await act(async () => {
      pending.resolve({ ok: true, message: "generic" });
      await pending.promise;
    });

    // Success: neutral, conditional copy — never claims delivery — and the
    // control stays available for another attempt.
    await waitFor(() =>
      expect(screen.getByTestId("auth-resend-status").textContent).toContain(
        "a new link has been requested"
      )
    );
    expect(screen.getByTestId("auth-resend-status").getAttribute("role")).toBe(
      "status"
    );
    expect(screen.getByTestId("auth-resend-status").textContent).not.toMatch(
      /we sent|has been sent|email resent/i
    );
    const sentButton = getResendButton();
    expect(sentButton.disabled).toBe(false);
    expect(sentButton.getAttribute("aria-busy")).toBeNull();
    expect(sentButton.textContent).toBe("Resend verification email again");
    expect(screen.queryByTestId("auth-error")).toBeNull();
    expect(screen.queryByTestId("auth-success")).toBeNull();
    expect(resendVerification).toHaveBeenCalledTimes(1);
    expect(resendVerification).toHaveBeenCalledWith(PENDING_EMAIL);
  });

  it("dispatches only one request for rapid repeated clicks in the same tick", async () => {
    renderModal();
    await registerPendingAccount();

    const pending = deferred();
    resendVerification.mockReturnValueOnce(pending.promise);

    const button = getResendButton();
    act(() => {
      for (let i = 0; i < 4; i += 1) {
        button.dispatchEvent(
          new MouseEvent("click", { bubbles: true, cancelable: true })
        );
      }
    });

    expect(resendVerification).toHaveBeenCalledTimes(1);

    // A click while the control is disabled after re-render is also ignored.
    fireEvent.click(button);
    expect(resendVerification).toHaveBeenCalledTimes(1);

    await act(async () => {
      pending.resolve({ ok: true, message: "generic" });
      await pending.promise;
    });
    await waitFor(() => expect(getResendButton().disabled).toBe(false));

    // Once settled, an explicit retry is accepted again.
    resendVerification.mockResolvedValueOnce({ ok: true, message: "generic" });
    fireEvent.click(getResendButton());
    await waitFor(() => expect(resendVerification).toHaveBeenCalledTimes(2));
  });

  it.each([
    ["network error", undefined, "We couldn't request a new link right now. Please try again."],
    ["provider 500", 500, "We couldn't request a new link right now. Please try again."],
    [
      "rate limit 429",
      429,
      "Too many requests. Please wait a moment before requesting another link.",
    ],
  ])(
    "keeps the control actionable after a %s and recovers on retry",
    async (_label, status, expectedMessage) => {
      renderModal();
      await registerPendingAccount();

      resendVerification.mockRejectedValueOnce(rejectWithStatus(status));
      fireEvent.click(getResendButton());

      const alert = await screen.findByTestId("auth-error");
      expect(alert.getAttribute("role")).toBe("alert");
      expect(alert.textContent).toBe(expectedMessage);
      // Failure never claims success, and the resend control remains mounted.
      expect(screen.queryByTestId("auth-resend-status")).toBeNull();
      const retryButton = getResendButton();
      expect(retryButton).toBeTruthy();
      expect(retryButton.disabled).toBe(false);
      expect(retryButton.textContent).toBe("Resend verification email");
      expect(resendVerification).toHaveBeenCalledTimes(1);

      // Retry from the same panel succeeds and clears the error copy.
      resendVerification.mockResolvedValueOnce({ ok: true, message: "generic" });
      fireEvent.click(getResendButton());
      await waitFor(() =>
        expect(screen.getByTestId("auth-resend-status").textContent).toContain(
          "a new link has been requested"
        )
      );
      expect(screen.queryByTestId("auth-error")).toBeNull();
      expect(getResendButton().disabled).toBe(false);
      expect(resendVerification).toHaveBeenCalledTimes(2);
    }
  );

  it("keeps the pending email and resend control after close and reopen", async () => {
    const { rerenderWith } = renderModal();
    await registerPendingAccount();

    rerenderWith({ open: false });
    expect(screen.queryByTestId("auth-modal-backdrop")).toBeNull();

    rerenderWith({ open: true });
    const panel = screen.getByTestId("auth-verification-required");
    expect(panel.textContent).toContain(PENDING_EMAIL);
    expect(panel.textContent).toContain("check your inbox for a verification");
    expect(panel.textContent).not.toMatch(/we sent/i);
    expect(getResendButton()).toBeTruthy();

    resendVerification.mockResolvedValueOnce({ ok: true, message: "generic" });
    fireEvent.click(getResendButton());
    await waitFor(() =>
      expect(screen.getByTestId("auth-resend-status").textContent).toContain(
        "a new link has been requested"
      )
    );
    expect(resendVerification).toHaveBeenCalledWith(PENDING_EMAIL);
  });

  it("ignores a late resend response for a previous pending address after a new registration", async () => {
    const { rerenderWith } = renderModal();
    await registerPendingAccount("first@example.com");

    const stale = deferred();
    resendVerification.mockReturnValueOnce(stale.promise);
    fireEvent.click(getResendButton());
    expect(resendVerification).toHaveBeenCalledWith("first@example.com");

    // Close, reopen, and register a different pending address while the old
    // resend request is still outstanding.
    rerenderWith({ open: false });
    rerenderWith({ open: true });
    fireEvent.click(screen.getByTestId("auth-tab-signup"));
    fireEvent.change(document.getElementById("auth-display-name"), {
      target: { value: "Second User" },
    });
    fireEvent.change(document.getElementById("auth-email"), {
      target: { value: "second@example.com" },
    });
    fireEvent.change(document.getElementById("auth-password"), {
      target: { value: "Sup3rSecret!" },
    });
    registerAccount.mockResolvedValueOnce({ ok: true, message: "generic" });
    fireEvent.click(screen.getByTestId("auth-submit"));
    await waitFor(() =>
      expect(screen.getByTestId("auth-verification-required").textContent).toContain(
        "second@example.com"
      )
    );
    const freshButton = getResendButton();
    expect(freshButton.disabled).toBe(false);
    expect(freshButton.textContent).toBe("Resend verification email");

    // The old request resolving must not attach its notice to the new email.
    await act(async () => {
      stale.resolve({ ok: true, message: "generic" });
      await stale.promise;
    });
    expect(screen.queryByTestId("auth-resend-status")).toBeNull();
    expect(getResendButton().disabled).toBe(false);

    resendVerification.mockResolvedValueOnce({ ok: true, message: "generic" });
    fireEvent.click(getResendButton());
    await waitFor(() =>
      expect(screen.getByTestId("auth-resend-status").textContent).toContain(
        "a new link has been requested"
      )
    );
    expect(resendVerification).toHaveBeenLastCalledWith("second@example.com");
    expect(resendVerification).toHaveBeenCalledTimes(2);
  });

  it("ignores a superseded same-email resend response after re-registration", async () => {
    const { rerenderWith } = renderModal();
    await registerPendingAccount(PENDING_EMAIL);

    const stale = deferred();
    resendVerification.mockReturnValueOnce(stale.promise);
    fireEvent.click(getResendButton());
    expect(resendVerification).toHaveBeenCalledTimes(1);
    expect(getResendButton().disabled).toBe(true);

    // Re-register the same address while the first resend is still in flight.
    rerenderWith({ open: false });
    rerenderWith({ open: true });
    fireEvent.click(screen.getByTestId("auth-tab-signup"));
    fireEvent.change(document.getElementById("auth-display-name"), {
      target: { value: "Pending User" },
    });
    fireEvent.change(document.getElementById("auth-email"), {
      target: { value: PENDING_EMAIL },
    });
    fireEvent.change(document.getElementById("auth-password"), {
      target: { value: "Sup3rSecret!" },
    });
    registerAccount.mockResolvedValueOnce({ ok: true, message: "generic" });
    fireEvent.click(screen.getByTestId("auth-submit"));
    await waitFor(() => expect(getResendButton().disabled).toBe(false));
    expect(screen.queryByTestId("auth-resend-status")).toBeNull();

    // Start a fresh resend for the new pending episode.
    const fresh = deferred();
    resendVerification.mockReturnValueOnce(fresh.promise);
    fireEvent.click(getResendButton());
    expect(resendVerification).toHaveBeenCalledTimes(2);
    expect(getResendButton().disabled).toBe(true);
    expect(getResendButton().textContent).toBe("Requesting new link…");

    // The superseded first request settling must not overwrite the fresh
    // request's loading state or release its in-flight guard.
    await act(async () => {
      stale.resolve({ ok: true, message: "generic" });
      await stale.promise;
    });
    expect(getResendButton().disabled).toBe(true);
    expect(getResendButton().textContent).toBe("Requesting new link…");
    expect(screen.getByTestId("auth-resend-status").textContent).toContain(
      "Requesting a new verification link"
    );
    // Clicking while the fresh request is in flight dispatches nothing.
    fireEvent.click(getResendButton());
    expect(resendVerification).toHaveBeenCalledTimes(2);

    await act(async () => {
      fresh.resolve({ ok: true, message: "generic" });
      await fresh.promise;
    });
    await waitFor(() =>
      expect(screen.getByTestId("auth-resend-status").textContent).toContain(
        "a new link has been requested"
      )
    );
    expect(getResendButton().disabled).toBe(false);
    expect(resendVerification).toHaveBeenCalledTimes(2);
  });

  it("shows the in-flight state again after close/reopen and still settles into neutral success", async () => {
    const { rerenderWith } = renderModal();
    await registerPendingAccount();

    const pending = deferred();
    resendVerification.mockReturnValueOnce(pending.promise);
    fireEvent.click(getResendButton());
    expect(resendVerification).toHaveBeenCalledTimes(1);

    rerenderWith({ open: false });
    rerenderWith({ open: true });

    const reopenedButton = getResendButton();
    expect(reopenedButton.disabled).toBe(true);
    expect(reopenedButton.textContent).toBe("Requesting new link…");

    await act(async () => {
      pending.resolve({ ok: true, message: "generic" });
      await pending.promise;
    });

    await waitFor(() =>
      expect(screen.getByTestId("auth-resend-status").textContent).toContain(
        "a new link has been requested"
      )
    );
    expect(getResendButton().disabled).toBe(false);
    expect(screen.getByTestId("auth-resend-status").getAttribute("role")).toBe(
      "status"
    );
    expect(resendVerification).toHaveBeenCalledTimes(1);
  });
});
