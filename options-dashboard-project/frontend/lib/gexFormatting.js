// Shared GEX display formatting.
//
// Formats a GEX value in Indian currency notation with crore/lakh thresholds
// and two-decimal precision. Presentation only — does not affect the GEX
// calculation methodology.
//
// Unit selection accounts for the displayed rounding precision so values that
// round to the next unit are promoted (e.g. 99,999.5 -> 1.00 L, 9,999,500 ->
// 1.00 Cr). A negative value that rounds to zero uses the zero convention
// ("+₹0") rather than displaying a negative zero.

const LAKH_THRESHOLD = 99_999.5; // rupees round to ₹1,00,000 at 0 decimals
const CRORE_THRESHOLD = 9_999_500; // lakh rounds to 100.00 L at 2 decimals (99.995 L)

export function fmtGex(v) {
  if (v == null || !Number.isFinite(v)) return "—";
  const abs = Math.abs(v);
  const negative = v < 0;

  if (abs >= CRORE_THRESHOLD) {
    const crore = Math.round(abs / 1e5) / 100;
    return `${negative ? "−" : "+"}₹${crore.toFixed(2)} Cr`;
  }
  if (abs >= LAKH_THRESHOLD) {
    const lakh = Math.round(abs / 1e3) / 100;
    return `${negative ? "−" : "+"}₹${lakh.toFixed(2)} L`;
  }

  const rupees = Math.round(abs);
  if (rupees === 0) return "+₹0";
  return `${negative ? "−" : "+"}₹${rupees.toLocaleString("en-IN")}`;
}
