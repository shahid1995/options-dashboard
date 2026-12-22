import { describe, it, expect, vi } from "vitest";
import { createCancellationRegistry } from "./cancellationRegistry";

describe("createCancellationRegistry", () => {
  it("is safe before registration and reports whether a callback is registered", () => {
    const registry = createCancellationRegistry();
    expect(registry.isRegistered()).toBe(false);
    expect(registry.cancel()).toBe(false);
  });

  it("cancels the registered callback synchronously and repeatedly", () => {
    const registry = createCancellationRegistry();
    const cancel = vi.fn();
    const unregister = registry.register(cancel);

    expect(registry.isRegistered()).toBe(true);
    expect(registry.cancel()).toBe(true);
    expect(cancel).toHaveBeenCalledTimes(1);
    // Repeated close paths are harmless; the flow's cancel() is idempotent.
    expect(registry.cancel()).toBe(true);
    expect(cancel).toHaveBeenCalledTimes(2);

    unregister();
    expect(registry.isRegistered()).toBe(false);
    expect(registry.cancel()).toBe(false);
  });

  it("a stale unregister does not clear a newer registration", () => {
    const registry = createCancellationRegistry();
    const first = vi.fn();
    const second = vi.fn();
    const unregisterFirst = registry.register(first);
    const unregisterSecond = registry.register(second);

    unregisterFirst();
    expect(registry.isRegistered()).toBe(true);
    registry.cancel();
    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledTimes(1);

    unregisterSecond();
    expect(registry.isRegistered()).toBe(false);
  });

  it("ignores non-function registrations", () => {
    const registry = createCancellationRegistry();
    const unregister = registry.register(null);
    expect(registry.isRegistered()).toBe(false);
    expect(() => unregister()).not.toThrow();
  });
});
