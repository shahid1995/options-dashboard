"use client";
import { C } from "@/lib/ui";
import { AppPanel } from "@/components/app/styles";
import { fmtNum, DASH } from "@/lib/dashboard/format";
import {
  MATRIX_COLUMNS,
  MATRIX_UNAVAILABLE_MESSAGE,
  formatMatrixAsOf,
} from "@/lib/dashboard/scenarioMatrix";

const thBase = {
  padding: "7px 8px",
  fontSize: 10.5,
  fontWeight: 700,
  color: C.muted,
  borderBottom: `1px solid ${C.border}`,
  background: C.surface2,
  whiteSpace: "nowrap",
};

export default function TopScenarioMatrix({
  model = null,
  loading = false,
  error = null,
  sessionExpired = false,
  noBrokerToken = false,
  onRefresh = null,
}) {
  const safeModel = model && typeof model === "object" ? model : null;
  const available = !!safeModel?.available && Array.isArray(safeModel.rows) && safeModel.rows.length === 2;
  const columns =
    Array.isArray(safeModel?.columns) && safeModel.columns.length === MATRIX_COLUMNS.length
      ? safeModel.columns
      : MATRIX_COLUMNS;
  const rows = available ? safeModel.rows : [];
  const universe = available ? safeModel.universe : null;
  const authMessage = sessionExpired
    ? "Broker session expired. Log in again to refresh the scenario matrix."
    : noBrokerToken
      ? "No broker token is available. Connect Upstox in Settings to load the scenario matrix."
      : null;
  const hasErrorState = !!error || !!authMessage;

  let state = "unavailable";
  if (available) state = "ok";
  else if (hasErrorState) state = "error";
  else if (loading) state = "loading";

  return (
    <section
      aria-label="Top scenario matrix"
      data-state={state}
      data-reason={safeModel?.reason ?? undefined}
      style={{ ...AppPanel, padding: "12px 14px", display: "grid", gap: 8 }}
    >
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "flex-start",
          gap: 8,
          flexWrap: "wrap",
        }}
      >
        <div>
          <h2 style={{ fontSize: 14, margin: 0 }}>Top scenario matrix</h2>
          <div
            style={{
              display: "flex",
              flexWrap: "wrap",
              gap: 10,
              marginTop: 3,
              fontSize: 11,
              color: C.muted,
            }}
          >
            {safeModel?.symbol && <span>{safeModel.symbol}</span>}
            {safeModel?.expiryDate && <span>{`Expiry ${safeModel.expiryDate}`}</span>}
            {safeModel?.interval && <span>{safeModel.interval}</span>}
            {available && <span>{`As of ${formatMatrixAsOf(safeModel.asOf)}`}</span>}
          </div>
        </div>
        {onRefresh && (
          <button
            type="button"
            onClick={onRefresh}
            disabled={loading}
            aria-label="Refresh scenario matrix"
            style={{
              fontSize: 11.5,
              padding: "5px 10px",
              borderRadius: 6,
              border: `1px solid ${C.border}`,
              background: "transparent",
              color: loading ? C.faint : C.gold,
              cursor: loading ? "default" : "pointer",
              fontFamily: "inherit",
            }}
          >
            {loading ? "Refreshing…" : "Refresh"}
          </button>
        )}
      </div>

      {loading && !available && !hasErrorState && (
        <div role="status" style={{ fontSize: 12.5, color: C.muted, padding: "6px 2px" }}>
          Loading scenario matrix…
        </div>
      )}

      {!available && (!loading || hasErrorState) && (
        <div
          role="status"
          data-state={hasErrorState ? "error" : "unavailable"}
          style={{
            fontSize: 12.5,
            color: hasErrorState ? C.gold : C.muted,
            border: `1px dashed ${C.border}`,
            borderRadius: 8,
            padding: "10px 12px",
            lineHeight: 1.5,
          }}
        >
          {error
            ? `Scenario matrix unavailable: ${error}`
            : authMessage || safeModel?.message || MATRIX_UNAVAILABLE_MESSAGE}
        </div>
      )}

      {available && (
        <>
          {(error || authMessage) && (
            <div
              role="alert"
              style={{
                fontSize: 11.5,
                color: C.gold,
                border: `1px solid ${C.border}`,
                borderRadius: 6,
                padding: "6px 10px",
              }}
            >
              {error ? `Refresh failed: ${error}` : authMessage}
            </div>
          )}
          <div
            style={{
              overflowX: "auto",
              border: `1px solid ${C.border}`,
              borderRadius: 8,
              maxWidth: "100%",
            }}
          >
            <table
              aria-label="Scenario matrix: previous and latest 3-minute bars"
              style={{
                width: "100%",
                minWidth: 720,
                borderCollapse: "collapse",
                fontSize: 12,
                whiteSpace: "nowrap",
              }}
            >
              <thead>
                <tr>
                  <th scope="col" style={{ ...thBase, textAlign: "left", position: "sticky", left: 0, zIndex: 2 }}>
                    3-min bar
                  </th>
                  {columns.map((column) => (
                    <th key={column.key} scope="col" style={{ ...thBase, textAlign: "right" }}>
                      {column.label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.key} style={{ borderTop: `1px solid ${C.border}` }}>
                    <th
                      scope="row"
                      style={{
                        padding: "7px 8px",
                        textAlign: "left",
                        fontWeight: 600,
                        fontSize: 12,
                        color: C.text,
                        position: "sticky",
                        left: 0,
                        background: C.surface,
                        borderRight: `1px solid ${C.border}`,
                        zIndex: 1,
                      }}
                    >
                      <div>{row.label}</div>
                      <div style={{ fontSize: 10.5, fontWeight: 400, color: C.muted, marginTop: 2 }}>
                        {`As of ${formatMatrixAsOf(row.asOf)}`}
                      </div>
                    </th>
                    {columns.map((column) => {
                      const value = row.values?.[column.key];
                      const display = fmtNum(value, 0);
                      return (
                        <td
                          key={column.key}
                          data-column={column.key}
                          style={{
                            padding: "7px 8px",
                            textAlign: "right",
                            fontVariantNumeric: "tabular-nums",
                            color:
                              value == null
                                ? C.faint
                                : value < 0
                                  ? C.red
                                  : C.text,
                          }}
                          title={display === DASH ? "Unavailable" : undefined}
                        >
                          {display}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {(universe?.atmStrike != null || universe?.referenceSpot != null) && (
            <div
              style={{
                display: "flex",
                gap: 12,
                flexWrap: "wrap",
                fontSize: 10.5,
                color: C.muted,
              }}
            >
              {universe?.atmStrike != null && <span>{`ATM ${fmtNum(universe.atmStrike)}`}</span>}
              {universe?.referenceSpot != null && (
                <span>{`Reference spot ${fmtNum(universe.referenceSpot, 2)}`}</span>
              )}
            </div>
          )}
        </>
      )}
    </section>
  );
}
