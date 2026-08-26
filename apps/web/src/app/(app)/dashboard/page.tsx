"use client";

import { Card, CardDescription, CardTitle } from "@/components/ui/card";
import { useMe } from "@/lib/api";

export default function DashboardPage() {
  const { data: me } = useMe();

  return (
    <div>
      <h1 className="text-2xl font-semibold tracking-tight">
        {me?.organization?.name ?? "Dashboard"}
      </h1>
      <p className="mt-2 text-sm text-muted-foreground">
        Signed in as {me?.user.email} · {me?.role?.toLowerCase()}
      </p>

      <Card className="mt-8">
        <CardTitle>No ledger connected yet</CardTitle>
        <CardDescription className="mt-2">
          Receivables, the Action Center, and AI recommendations arrive in the phases that
          build them. The foundation — authentication, your organization, members,
          invitations, and the audit trail — is live now.
        </CardDescription>
      </Card>
    </div>
  );
}
