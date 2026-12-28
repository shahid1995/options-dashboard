"use client";
import { useRef, useState } from "react";
import { C } from "@/lib/ui";
import { AppPanel } from "@/components/app/styles";
import { fmtNum, fmtSigned, fmtDecimal, DASH } from "@/lib/dashboard/format";
import { fmtGex } from "@/lib/gexFormatting";

const VIEWS = [
  { id: "oi", label: "OI & Change in OI" },
  { id: "volume", label: "Volume" },
  { id: "greeks", label: "Greeks" },
  { id: "gex", label: "GEX" },
];

function chgColor(value) {
  if (value == null) return C.muted;
  return value > 0 ? C.green : value < 0 ? C.red : C.muted;
}

function statusColor(status) {
  if (status === "available") return C.green;
  if (status === "partial") return C.gold;
  return C.muted;
}

function getColumns(view) {
  switch (view) {
    case "volume":
      return [
        { key: "strike", label: "Strike", align: "center", sticky: true, render: (row) => fmtNum(row.strike) },
        { key: "callVolume", label: "Call Volume", render: (row) => fmtNum(row.call.volume) },
        { key: "putVolume", label: "Put Volume", render: (row) => fmtNum(row.put.volume) },
      ];
    case "greeks":
      return [
        { key: "strike", label: "Strike", align: "center", sticky: true, render: (row) => fmtNum(row.strike) },
        { key: "callIv", label: "Call IV", render: (row) => fmtDecimal(row.call.iv) },
        { key: "callDelta", label: "Call Delta", render: (row) => fmtDecimal(row.call.delta) },
        { key: "callGamma", label: "Call Gamma", render: (row) => fmtDecimal(row.call.gamma) },
        { key: "callTheta", label: "Call Theta", render: (row) => fmtDecimal(row.call.theta) },
        { key: "callVega", label: "Call Vega", render: (row) => fmtDecimal(row.call.vega) },
        { key: "putIv", label: "Put IV", render: (row) => fmtDecimal(row.put.iv) },
        { key: "putDelta", label: "Put Delta", render: (row) => fmtDecimal(row.put.delta) },
        { key: "putGamma", label: "Put Gamma", render: (row) => fmtDecimal(row.put.gamma) },
        { key: "putTheta", label: "Put Theta", render: (row) => fmtDecimal(row.put.theta) },
        { key: "putVega", label: "Put Vega", render: (row) => fmtDecimal(row.put.vega) },
      ];
    case "gex":
      return [
        { key: "strike", label: "Strike", align: "center", sticky: true, render: (row) => fmtNum(row.strike) },
        { key: "callGex", label: "Call GEX", render: (row) => fmtGex(row.gex?.callGex) },
        { key: "putGex", label: "Put GEX", render: (row) => fmtGex(row.gex?.putGex) },
        { key: "netGex", label: "Net GEX", render: (row) => fmtGex(row.gex?.netGex) },
        {
          key: "status",
          label: "Status",
          render: (row) => row.gex?.status ?? "unavailable",
          cellStyle: (row) => ({ color: statusColor(row.gex?.status) }),
        },
      ];
    case "oi":
    default:
      return [
        { key: "strike", label: "Strike", align: "center", sticky: true, render: (row) => fmtNum(row.strike) },
        { key: "callOi", label: "Call OI", render: (row) => fmtNum(row.call.oi) },
        {
          key: "callChgOi",
          label: "Call Chg OI",
          render: (row) => fmtSigned(row.call.chg_oi),
          cellStyle: (row) => ({ color: chgColor(row.call.chg_oi) }),
        },
        { key: "putOi", label: "Put OI", render: (row) => fmtNum(row.put.oi) },
        {
          key: "putChgOi",
          label: "Put Chg OI",
          render: (row) => fmtSigned(row.put.chg_oi),
          cellStyle: (row) => ({ color: chgColor(row.put.chg_oi) }),
        },
      ];
  }
}

export default function ChainAnalyticsTable({ model, initialView = "oi" }) {
  const [view, setView] = useState(VIEWS.some((v) => v.id === initialView) ? initialView : "oi");
  const tabRefs = useRef([]);
  const rows = Array.isArray(model?.rows) ? model.rows : [];
  const columns = getColumns(view);

  const selectAndFocus = (index) => {
    const next = VIEWS[index];
    if (!next) return;
    setView(next.id);
    tabRefs.current[index]?.focus();
  };

  const handleTabKeyDown = (event, index) => {
    let nextIndex = null;
    if (event.key === "ArrowRight") nextIndex = (index + 1) % VIEWS.length;
    else if (event.key === "ArrowLeft") nextIndex = (index - 1 + VIEWS.length) % VIEWS.length;
    else if (event.key === "Home") nextIndex = 0;
    else if (event.key === "End") nextIndex = VIEWS.length - 1;
    if (nextIndex === null) return;
    event.preventDefault();
    selectAndFocus(nextIndex);
  };

  return (
    <section aria-label="Per-strike chain analytics" style={AppPanel}>
      <div
        role="tablist"
        aria-label="Chain analytics view"
        style={{ display: "flex", gap: 6, flexWrap: "wrap", marginBottom: 10 }}
      >
        {VIEWS.map((v, index) => {
          const active = view === v.id;
          return (
            <button
              key={v.id}
              ref={(el) => { tabRefs.current[index] = el; }}
              id={`chain-view-tab-${v.id}`}
              type="button"
              role="tab"
              aria-selected={active}
              aria-controls="chain-analytics-panel"
              tabIndex={active ? 0 : -1}
              onClick={() => setView(v.id)}
              onKeyDown={(event) => handleTabKeyDown(event, index)}
              style={{
                fontSize: 12,
                padding: "6px 12px",
                borderRadius: 6,
                border: `1px solid ${active ? C.gold : C.border}`,
                background: active ? "rgba(201,161,90,0.1)" : "transparent",
                color: active ? C.gold : C.muted,
                fontWeight: active ? 600 : 400,
                cursor: "pointer",
                fontFamily: "inherit",
              }}
            >
              {v.label}
            </button>
          );
        })}
      </div>

      <div id="chain-analytics-panel" role="tabpanel" aria-labelledby={`chain-view-tab-${view}`}>
      {rows.length === 0 ? (
        <div style={{ fontSize: 12.5, color: C.muted, padding: "12px 4px" }}>No strikes available.</div>
      ) : (
        <div
          style={{
            overflowX: "auto",
            border: `1px solid ${C.border}`,
            borderRadius: 8,
          }}
        >
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12.5, whiteSpace: "nowrap" }}>
            <thead style={{ position: "sticky", top: 0, background: C.surface, zIndex: 2 }}>
              <tr>
                {columns.map((col) => (
                  <th
                    key={col.key}
                    scope="col"
                    style={{
                      padding: "8px",
                      textAlign: col.align ?? "right",
                      fontSize: 10.5,
                      fontWeight: 700,
                      color: col.key === "strike" ? C.gold : C.muted,
                      borderBottom: `1px solid ${C.border}`,
                      position: col.sticky ? "sticky" : undefined,
                      left: col.sticky ? 0 : undefined,
                      background: C.surface,
                      zIndex: col.sticky ? 3 : undefined,
                    }}
                  >
                    {col.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, idx) => {
                const isAtm = model?.atmStrike != null && row.strike === model.atmStrike;
                return (
                  <tr
                    key={`${row.strike ?? "missing"}-${idx}`}
                    data-atm={isAtm ? "true" : undefined}
                    data-gex-status={view === "gex" ? row.gex?.status ?? "unavailable" : undefined}
                    style={{
                      borderTop: `1px solid ${C.border}`,
                      background: isAtm ? "rgba(201,161,90,0.06)" : "transparent",
                    }}
                  >
                    {columns.map((col) => (
                      <td
                        key={col.key}
                        style={{
                          padding: "6px 8px",
                          textAlign: col.align ?? "right",
                          ...(col.sticky
                            ? {
                                position: "sticky",
                                left: 0,
                                background: isAtm ? "rgba(201,161,90,0.06)" : C.surface,
                                zIndex: 1,
                                borderRight: `1px solid ${C.border}`,
                              }
                            : {}),
                          ...(col.cellStyle ? col.cellStyle(row) : {}),
                        }}
                      >
                        {col.render(row) ?? DASH}
                      </td>
                    ))}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      </div>
    </section>
  );
}
