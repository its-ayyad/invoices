"use client";

/**
 * The authenticated shell, and the one place onboarding is enforced client-side.
 *
 * A user with no membership gets `409 ONBOARDING_REQUIRED` from every org-scoped
 * endpoint (API §1.3). `/me` is the exception that answers normally, so the
 * shell asks it once and routes on the answer. The server remains the authority
 * -- this only decides what to render.
 */

import { UserButton } from "@clerk/nextjs";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import * as React from "react";

import { ThemeToggle } from "@/components/theme-toggle";
import { useMe } from "@/lib/api";

const NAV = [
  { href: "/dashboard", label: "Dashboard" },
  { href: "/actions", label: "Actions" },
  { href: "/invoices", label: "Invoices" },
  { href: "/customers", label: "Customers" },
  { href: "/settings/integrations", label: "Integrations" },
  { href: "/settings/members", label: "Members" },
] as const;

export default function AppLayout({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const { data: me, isPending, isError } = useMe();

  const needsOnboarding = me !== undefined && !me.onboarding.organization_created;
  const onOnboarding = pathname.startsWith("/onboarding");

  React.useEffect(() => {
    if (needsOnboarding && !onOnboarding) router.replace("/onboarding");
    if (!needsOnboarding && onOnboarding && me !== undefined) router.replace("/dashboard");
  }, [needsOnboarding, onOnboarding, me, router]);

  if (isPending) {
    return <Shell>{null}</Shell>;
  }

  if (isError) {
    return (
      <Shell>
        <p className="text-sm text-muted-foreground">
          We could not load your account. Refresh to try again.
        </p>
      </Shell>
    );
  }

  // Render nothing rather than the wrong page while the redirect above lands.
  if (needsOnboarding !== onOnboarding) {
    return <Shell>{null}</Shell>;
  }

  return (
    <Shell organizationName={me?.organization?.name} role={me?.role ?? null}>
      {children}
    </Shell>
  );
}

function Shell({
  children,
  organizationName,
  role,
}: {
  children: React.ReactNode;
  organizationName?: string | undefined;
  role?: string | null;
}) {
  return (
    <div className="min-h-dvh">
      <header className="border-b border-border">
        <div className="mx-auto flex max-w-5xl items-center justify-between px-6 py-4">
          <div className="flex items-center gap-6">
            <Link href="/dashboard" className="font-semibold">
              Chase
            </Link>
            {organizationName !== undefined && (
              <nav className="flex gap-4 text-sm text-muted-foreground">
                {NAV.map((item) => (
                  <Link key={item.href} href={item.href} className="hover:text-foreground">
                    {item.label}
                  </Link>
                ))}
              </nav>
            )}
          </div>
          <div className="flex items-center gap-4">
            <ThemeToggle />
            {organizationName !== undefined && (
              <span className="text-sm text-muted-foreground">
                {organizationName}
                {role !== null && role !== undefined ? ` · ${role.toLowerCase()}` : ""}
              </span>
            )}
            <UserButton />
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-5xl px-6 py-10">{children}</main>
    </div>
  );
}
