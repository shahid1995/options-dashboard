import StrategyLabClientPage from "./ClientPage";
import { publicPageMetadata } from "@/lib/publicMetadata";

export const metadata = publicPageMetadata({
  title: "Strategy Lab",
  description:
    "Build multi-leg option strategies, analyze payoff and risk, stress-test scenarios, and paper trade — all from the Strategy Lab.",
});

export default function StrategyLabPage() {
  return <StrategyLabClientPage />;
}
