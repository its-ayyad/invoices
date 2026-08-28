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
      <html lang="en" suppressHydrationWarning>
        <head>
          {/* Applies the saved theme before first paint. Without it the page
              renders light, then flips — the flash is worse than no toggle. */}
          <script
            dangerouslySetInnerHTML={{
              __html: `try{var t=localStorage.getItem("chase.theme");if(t==="dark"||t==="light"){document.documentElement.setAttribute("data-theme",t)}}catch(e){}`,
            }}
          />
        </head>
        <body>
          <Providers>{children}</Providers>
        </body>
      </html>
    </ClerkProvider>
  );
}
