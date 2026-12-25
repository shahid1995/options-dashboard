import MarketIntelligenceClientPage from "./ClientPage";
import { publicPageMetadata } from "@/lib/publicMetadata";

export const metadata = publicPageMetadata({
  title: "Market Intelligence",
  description:
    "Go beyond the option chain. Analyze OI, volume, IV, Greeks, PCR, max pain and market structure across Indian index option chains.",
});

export default function MarketIntelligencePage() {
  return <MarketIntelligenceClientPage />;
}
