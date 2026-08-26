import { ClerkProvider } from "@clerk/nextjs";
import type { Metadata } from "next";

import { Providers } from "@/lib/api";

import "./globals.css";

export const metadata: Metadata = {
  title: "Chase — get paid without chasing your customers",
  description:
    "An AI-assisted accounts-receivable assistant for small B2B service businesses.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <ClerkProvider>
      <html lang="en">
        <body>
          <Providers>{children}</Providers>
        </body>
      </html>
    </ClerkProvider>
  );
}
