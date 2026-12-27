import { describe, it, expect } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import TopScenarioMatrix from "./TopScenarioMatrix";
import {
  MATRIX_COLUMNS,
  buildScenarioMatrixModel,
} from "@/lib/dashboard/scenarioMatrix";

function makePayload(overrides = {}) {
  return {
    status: "ok",
    reason: null,
    message: null,
    symbol: "NIFTY",
    expiry_date: "2026-12-29",
    interval: "3min",
    as_of: "2026-12-24T11:33:00+05:30",
    universe: {
      atm_strike: 25350,
      ce_strikes: [25350, 25400, 25450, 25500, 25550],
      pe_strikes: [25350, 25300, 25250, 25200, 25150],
      reference_spot: 25342.85,
    },
    columns: MATRIX_COLUMNS,
    rows: [
      {
        key: "previous",
        label: "Previous 3-min bar",
        as_of: "2026-12-24T11:30:00+05:30",
        values: {
          vix_down_ce_down: 3,
          vix_up_ce_up: 2,
          vix_down_pe_up: 1,
          vix_up_pe_down: 0,
          pe_down_minus_ce_down: -3,
          ce_up_minus_pe_up: 1,
        },
      },
      {
        key: "reference",
        label: "Latest 3-min bar",
        as_of: "2026-12-24T11:33:00+05:30",
        values: {
          vix_down_ce_down: 15,
          vix_up_ce_up: 1,
          vix_down_pe_up: 13,
          vix_up_pe_down: 0,
          pe_down_minus_ce_down: -15,
          ce_up_minus_pe_up: -12,
        },
      },
    ],
    ...overrides,
  };
}

function render(model, props = {}) {
  return renderToStaticMarkup(<TopScenarioMatrix model={model} {...props} />);
}

describe("TopScenarioMatrix", () => {
  it("renders two rows and six approved scenario columns with accessible headers", () => {
    const html = render(buildScenarioMatrixModel(makePayload()));
    expect(html).toContain("Top scenario matrix");
    expect(html).toContain("Previous 3-min bar");
    expect(html).toContain("Latest 3-min bar");
    for (const column of MATRIX_COLUMNS) {
      expect(html).toContain(column.label);
    }
    // Column headers + row headers expose scope for assistive tech.
    expect(html.match(/scope="col"/g)).toHaveLength(7);
    expect(html.match(/scope="row"/g)).toHaveLength(2);
    expect(html).toContain('aria-label="Top scenario matrix"');
    expect(html).toContain("overflow-x:auto");
  });

  it("renders counts, negative differences, zeros, and as-of timestamps", () => {
    const html = render(buildScenarioMatrixModel(makePayload()));
    expect(html).toContain("-3");
    expect(html).toContain("-15");
    expect(html).toContain("-12");
    expect(html).toContain(">0<");
    expect(html).toContain("24 Dec 2026, 11:30 IST");
    expect(html).toContain("24 Dec 2026, 11:33 IST");
    expect(html).toContain("As of 24 Dec 2026, 11:33 IST");
    expect(html).toContain("ATM 25,350");
    expect(html).toContain("Reference spot 25,342.85");
  });

  it("renders em dashes for missing or invalid cell values", () => {
    const payload = makePayload();
    payload.rows[0].values = {
      vix_down_ce_down: null,
      vix_up_ce_up: "NaN",
      vix_down_pe_up: undefined,
      vix_up_pe_down: 2.5,
      pe_down_minus_ce_down: true,
    };
    const html = render(buildScenarioMatrixModel(payload));
    expect(html.match(/—/g).length).toBeGreaterThanOrEqual(6);
    expect(html).not.toContain("NaN");
    expect(html).not.toContain("undefined");
  });

  it("renders an explicit unavailable state when no matrix is supplied", () => {
    const html = render(buildScenarioMatrixModel(null));
    expect(html).toContain("Top scenario matrix");
    expect(html).toContain("Scenario matrix unavailable.");
    expect(html).toContain('data-state="unavailable"');
    expect(html).not.toContain("<table");
    expect(html).not.toContain("NaN");
    expect(html).not.toContain("undefined");
  });

  it("renders the backend unavailable message and reason without rows", () => {
    const model = buildScenarioMatrixModel({
      status: "unavailable",
      reason: "insufficient_history",
      message: "Not enough aligned 3-minute history.",
      symbol: "NIFTY",
      expiry_date: "2026-12-29",
      interval: "3min",
      as_of: null,
      universe: null,
      columns: MATRIX_COLUMNS,
      rows: [],
    });
    const html = render(model);
    expect(html).toContain("Not enough aligned 3-minute history.");
    expect(html).toContain('data-reason="insufficient_history"');
    expect(html).not.toContain("<table");
  });

  it("shows loading before the first payload and while refreshing an available matrix", () => {
    const loadingHtml = render(buildScenarioMatrixModel(null), { loading: true });
    expect(loadingHtml).toContain("Loading scenario matrix…");
    expect(loadingHtml).not.toContain("<table");

    const refreshingHtml = render(buildScenarioMatrixModel(makePayload()), {
      loading: true,
      onRefresh: () => {},
    });
    expect(refreshingHtml).toContain("<table");
    expect(refreshingHtml).toContain("Refreshing…");
    expect(refreshingHtml).toContain("disabled");
  });

  it("shows an explicit error state and keeps an available matrix visible on refresh failure", () => {
    const errorHtml = render(buildScenarioMatrixModel(null), {
      error: "Could not reach the server.",
      onRefresh: () => {},
    });
    expect(errorHtml).toContain("Scenario matrix unavailable: Could not reach the server.");
    expect(errorHtml).toContain('data-state="error"');
    expect(errorHtml).toContain("Refresh");

    const staleHtml = render(buildScenarioMatrixModel(makePayload()), {
      error: "Could not reach the server.",
    });
    expect(staleHtml).toContain("<table");
    expect(staleHtml).toContain("Refresh failed: Could not reach the server.");
  });

  it("keeps a failed-load error visible while retrying instead of showing a blank area", () => {
    const html = render(buildScenarioMatrixModel(null), {
      loading: true,
      error: "Could not reach the server.",
      onRefresh: () => {},
    });
    expect(html).toContain("Scenario matrix unavailable: Could not reach the server.");
    expect(html).toContain('data-state="error"');
    expect(html).toContain("Refreshing…");
    expect(html).not.toContain("Loading scenario matrix…");
    expect(html).not.toContain('data-state="loading"');
  });

  it("renders scoped session-expired and missing-broker messages inside the panel", () => {
    const expired = render(buildScenarioMatrixModel(null), {
      sessionExpired: true,
      onRefresh: () => {},
    });
    expect(expired).toContain("Broker session expired. Log in again to refresh the scenario matrix.");
    expect(expired).toContain('data-state="error"');
    expect(expired).toContain("Refresh");
    expect(expired).not.toContain("Loading scenario matrix…");

    const noBroker = render(buildScenarioMatrixModel(null), {
      noBrokerToken: true,
      onRefresh: () => {},
    });
    expect(noBroker).toContain(
      "No broker token is available. Connect Upstox in Settings to load the scenario matrix."
    );
    expect(noBroker).toContain("Refresh");
    expect(noBroker).not.toContain("No Broker Connected");
  });

  it("keeps an available matrix visible with a refresh-auth alert when refresh auth fails", () => {
    const html = render(buildScenarioMatrixModel(makePayload()), { sessionExpired: true });
    expect(html).toContain("<table");
    expect(html).toContain("Broker session expired. Log in again to refresh the scenario matrix.");
    expect(html).toMatch(/role="alert"/);
  });

  it("renders a refresh button only when a handler is provided", () => {
    expect(render(buildScenarioMatrixModel(makePayload()))).not.toContain("Refresh scenario matrix");
    const html = render(buildScenarioMatrixModel(makePayload()), { onRefresh: () => {} });
    expect(html).toContain('aria-label="Refresh scenario matrix"');
    expect(html).toContain(">Refresh<");
  });

  it("does not treat an arbitrary object without a valid model as data", () => {
    const html = render({});
    expect(html).toContain("Scenario matrix unavailable.");
    expect(html).not.toContain("<table");
    expect(html).not.toContain("NaN");
    expect(html).not.toContain("undefined");
  });
});
