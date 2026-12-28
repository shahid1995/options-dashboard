// The per-request CSP nonce is issued by middleware.js. Next.js can only apply
// a nonce to its inline bootstrap/streaming scripts during dynamic rendering,
// so all routes render per request instead of being prerendered at build time.
export const dynamic = "force-dynamic";

export const metadata = {
  title: {
    default: "Options Dashboard — Options Trading & Analysis Platform",
    template: "%s | Options Dashboard",
  },
  description:
    "A professional options analysis and paper-trading platform for Indian index options — live chains, strategy builder, paper & live execution modes, portfolio analytics, and risk controls.",
};

export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body style={{ margin: 0, background: "#0B0E14", color: "#E7E9EE", fontFamily: "system-ui, sans-serif" }}>
        {children}
      </body>
    </html>
  );
}
