import PublicLayout from "@/components/public/PublicLayout";

const SITE_TITLE = "StrikeNova — Options Intelligence & Paper Trading";
const SITE_DESCRIPTION =
  "StrikeNova is an options analytics and paper-trading platform for NSE and BSE index options. Explore positioning, GEX, Greeks, implied volatility and illustrative strategy workflows. All execution is paper-only.";

export const metadata = {
  title: {
    // `absolute` prevents the root layout's "%s | Options Dashboard" template
    // from wrapping the public homepage title, while `template` still applies
    // to public child pages.
    absolute: SITE_TITLE,
    template: "%s | StrikeNova",
  },
  description: SITE_DESCRIPTION,
  applicationName: "StrikeNova",
  keywords: [
    "StrikeNova",
    "options analytics",
    "paper trading",
    "GEX",
    "gamma flip",
    "PCR",
    "Greeks",
    "implied volatility",
    "NSE index options",
    "BSE index options",
  ],
  openGraph: {
    type: "website",
    siteName: "StrikeNova",
    locale: "en_IN",
    title: SITE_TITLE,
    description: SITE_DESCRIPTION,
  },
  twitter: {
    card: "summary",
    title: SITE_TITLE,
    description: SITE_DESCRIPTION,
  },
  robots: {
    index: true,
    follow: true,
  },
  // Canonical URL, metadataBase, OG image and sitemap URL are intentionally
  // omitted until an approved public StrikeNova domain and verified asset exist.
};

export default function PublicGroupLayout({ children }) {
  return <PublicLayout>{children}</PublicLayout>;
}
