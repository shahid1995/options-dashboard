import AboutClientPage from "./ClientPage";
import { publicPageMetadata } from "@/lib/publicMetadata";

export const metadata = publicPageMetadata({
  title: "About — Options Intelligence for Structured Decisions",
  description:
    "StrikeNova is built to make options analysis more structured. Learn about the product philosophy, principles and what we are building next.",
});

export default function AboutPage() {
  return <AboutClientPage />;
}
