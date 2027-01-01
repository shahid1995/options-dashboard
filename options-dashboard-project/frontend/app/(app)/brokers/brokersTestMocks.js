import { vi } from "vitest";
import { authApiMock } from "@/test/authMocks";

export function brokersApiMock() {
  return authApiMock({
    getAnalyticsTokenStatus: vi.fn(),
    getBrokerProfile: vi.fn(),
    getPaperCapital: vi.fn(),
    getMarketStatus: vi.fn(),
    isAuthError: vi.fn((e) => e?.response?.status === 401),
  });
}

export function brokerConnectionPanelMock() {
  return { default: () => null };
}

export function settingsSectionsMock() {
  return {
    BrokerSection: () => null,
    AnalyticsTokenSection: () => null,
  };
}
