import type { Metadata } from "next";

import { ResearchView } from "@/components/ResearchView";

export const metadata: Metadata = {
  title: "Research · Sirb",
  description: "Intelligence V2: measured signal outcomes and simulated backtests (admin only).",
  robots: { index: false },
};

export default function ResearchPage() {
  return <ResearchView />;
}
