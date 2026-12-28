import { C } from "@/lib/ui";
import { AppPanel } from "@/components/app/styles";
import { fmtNum, fmtSigned, DASH } from "@/lib/dashboard/format";
import { topBy } from "@/lib/dashboard/rankings";

const BLOCKS = [
  { metric: "oi", label: "Open Interest" },
  { metric: "volume", label: "Volume" },
  { metric: "chg_oi", label: "Change in OI" },
];

function formatMetric(metric, value) {
  return metric === "chg_oi" ? fmtSigned(value) : fmtNum(value);
}

function RankedSide({ rows, metric, side }) {
  const { items, total } = topBy(rows, metric, side, 5);
  const sideColor = side === "call" ? C.green : C.red;
  const label = side === "call" ? "Call" : "Put";

  return (
    <div style={{ minWidth: 0 }}>
      <div
        style={{
          fontSize: 11,
          fontWeight: 700,
          letterSpacing: 0.5,
          color: sideColor,
          marginBottom: 6,
        }}
      >
        {label}
      </div>
      {items.length === 0 ? (
        <div style={{ fontSize: 12, color: C.muted, padding: "4px 0" }}>No data</div>
      ) : (
        <div>
          {items.map((item, idx) => (
            <div
              key={`${item.strike ?? "missing"}-${idx}`}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 8,
                padding: "4px 0",
                fontSize: 12.5,
                borderBottom: `1px solid ${C.border}`,
              }}
            >
              <span style={{ color: C.faint, fontSize: 10.5, width: 16 }}>{idx + 1}</span>
              <span style={{ flex: 1 }}>{fmtNum(item.strike)}</span>
              <span style={{ fontWeight: 600, fontVariantNumeric: "tabular-nums" }}>
                {formatMetric(metric, item.value)}
              </span>
            </div>
          ))}
        </div>
      )}
      <div
        style={{
          display: "flex",
          justifyContent: "flex-end",
          paddingTop: 6,
          fontSize: 12,
          fontWeight: 700,
          color: C.text,
        }}
      >
        <span>{`Total: ${total == null ? DASH : formatMetric(metric, total)}`}</span>
      </div>
    </div>
  );
}

export default function RankedBlocks({ model }) {
  const rows = Array.isArray(model?.rows) ? model.rows : [];

  return (
    <section aria-label="Top 5 ranked strikes" style={{ display: "grid", gap: 12 }}>
      {BLOCKS.map((block) => (
        <div key={block.metric} style={AppPanel}>
          <h3
            style={{
              fontSize: 12,
              fontWeight: 800,
              letterSpacing: 0.7,
              color: C.muted,
              margin: "0 0 10px 0",
            }}
          >
            {`${block.label} — Top 5`}
          </h3>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fit, minmax(190px, 1fr))",
              gap: 16,
            }}
          >
            <RankedSide rows={rows} metric={block.metric} side="call" />
            <RankedSide rows={rows} metric={block.metric} side="put" />
          </div>
        </div>
      ))}
    </section>
  );
}
