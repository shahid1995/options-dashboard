/**
 * Synchronous cancellation registry.
 *
 * Bridges parent-owned modal close paths with an async flow controller that is
 * owned by a child component (for example the Google Sign-In readiness wait).
 * Registration returns an unregister function; cancel() invokes the currently
 * registered callback immediately and is safe to call repeatedly. Registered
 * callbacks must therefore be idempotent.
 */
export function createCancellationRegistry() {
  let activeCancel = null;

  return {
    register(cancel) {
      if (typeof cancel !== "function") return () => {};
      activeCancel = cancel;
      return () => {
        if (activeCancel === cancel) activeCancel = null;
      };
    },
    cancel() {
      if (!activeCancel) return false;
      activeCancel();
      return true;
    },
    isRegistered() {
      return Boolean(activeCancel);
    },
  };
}
