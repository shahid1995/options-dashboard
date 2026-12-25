import FeaturesClientPage from "./ClientPage";
import { publicPageMetadata } from "@/lib/publicMetadata";

export const metadata = publicPageMetadata({
  title: "Features",
  description:
    "Explore the full feature set of StrikeNova: market intelligence, strategy lab, risk analysis, paper trading, and analytical tools for Indian index options.",
});

export default function FeaturesPage() {
  return <FeaturesClientPage />;
}
