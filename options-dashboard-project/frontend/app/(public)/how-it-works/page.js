import HowItWorksClientPage from "./ClientPage";
import { publicPageMetadata } from "@/lib/publicMetadata";

export const metadata = publicPageMetadata({
  title: "How It Works",
  description:
    "From market observation to structured decision. The six-step StrikeNova workflow: Observe, Analyze, Build, Test, Paper Trade and Review.",
});

export default function HowItWorksPage() {
  return <HowItWorksClientPage />;
}
