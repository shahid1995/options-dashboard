import { C } from "@/lib/ui";
import { MetricCard } from "@/components/app/styles";
import { fmtNum, fmtRatio, fmtTime, DASH } from "@/lib/dashboard/format";
import { fmtGex } from "@/lib/gexFormatting";

export default function DashboardSummaryStrip({ model, lastUpdated = null }) {
  const summary = model?.summary ?? {};
  const totals = summary.totals ?? {};
  const gex = summary.gex ?? {};
  const gexNet = gex.netGex ?? null;
  const gexStatus = gex.availabilityStatus ?? null;

  let gexColor = C.muted;
  if (gexNet != null) gexColor = gexNet > 0 ? C.green : gexNet < 0 ? C.red : C.text;

  return (
    <section aria-label="Dashboard summary">
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          gap: 12,
          marginBottom: 8,
          fontSize: 12,
          color: C.muted,
        }}
      >
        <span style={{ color: C.gold, fontWeight: 700 }}>{model?.symbol ?? DASH}</span>
        <span>{`Expiry ${model?.expiryDate ?? DASH}`}</span>
        <span>{`Updated ${fmtTime(lastUpdated)}`}</span>
        {gexStatus && gexStatus !== "available" && (
          <span style={{ color: C.gold }}>{`GEX status: ${gexStatus}`}</span>
        )}
      </div>
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(140px, 1fr))",
          gap: 8,
        }}
      >
        <MetricCard label="SPOT" value={fmtNum(model?.spot, 2)} color={C.gold} />
        <MetricCard label="CALL OI" value={fmtNum(totals.callOI)} color={C.red} />
        <MetricCard label="PUT OI" value={fmtNum(totals.putOI)} color={C.green} />
        <MetricCard
          label="PCR (OI)"
          value={fmtRatio(summary.pcr)}
          color={summary.pcr == null ? C.muted : summary.pcr > 1 ? C.green : summary.pcr < 0.8 ? C.red : C.text}
          hint="Put OI ÷ Call OI"
        />
        <MetricCard label="MAX PAIN" value={fmtNum(summary.maxPain)} color={C.gold} hint="Writer-wins strike" />
        <MetricCard
          label="NET GEX"
          value={fmtGex(gexNet)}
          color={gexColor}
          hint={gexStatus ? `Canonical GEX · ${gexStatus}` : "Canonical GEX"}
        />
      </div>
    </section>
  );
}
