import PaperTradingClientPage from "./ClientPage";
import { publicPageMetadata } from "@/lib/publicMetadata";

export const metadata = publicPageMetadata({
  title: "Paper Trading",
  description:
    "Practice options trading with simulated capital. All execution in StrikeNova is paper-only — no real broker orders are placed.",
});

export default function PaperTradingPage() {
  return <PaperTradingClientPage />;
}
