"use client";

/**
 * Step 1 of onboarding, and the only step in the MVP's first phase.
 *
 * The QuickBooks connection step lands in Phase 2. It is shown here as an
 * explicitly-disabled future step rather than omitted, so the checklist a user
 * sees is honest about what remains.
 */

import { useRouter } from "next/navigation";
import * as React from "react";

import { Button } from "@/components/ui/button";
import { Card, CardDescription, CardTitle } from "@/components/ui/card";
import { Input, Label, Select } from "@/components/ui/input";
import { errorMessage, useCreateOrganization } from "@/lib/api";

const CURRENCIES = ["USD", "GBP", "EUR", "CAD", "AUD"] as const;

export default function OnboardingPage() {
  const router = useRouter();
  const createOrganization = useCreateOrganization();

  const [name, setName] = React.useState("");
  const [currency, setCurrency] = React.useState<string>("USD");

  // The browser knows the user's zone; asking them to pick one from a list of
  // 400 is a worse first impression than getting it right and letting them
  // change it in settings.
  const timezone = React.useMemo(
    () => Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
    [],
  );

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault();
    await createOrganization.mutateAsync({ name: name.trim(), timezone, currency });
    router.replace("/dashboard");
  }

  return (
    <div className="mx-auto max-w-lg">
      <h1 className="text-2xl font-semibold tracking-tight">Create your organization</h1>
      <p className="mt-2 text-sm text-muted-foreground">
        This is the workspace your invoices, customers, and teammates live in.
      </p>

      <Card className="mt-8">
        <form onSubmit={onSubmit} className="grid gap-4">
          <div className="grid gap-2">
            <Label htmlFor="name">Business name</Label>
            <Input
              id="name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="Northwind Studio"
              required
              maxLength={255}
            />
          </div>

          <div className="grid gap-2">
            <Label htmlFor="currency">Currency</Label>
            <Select
              id="currency"
              value={currency}
              onChange={(event) => setCurrency(event.target.value)}
            >
              {CURRENCIES.map((code) => (
                <option key={code} value={code}>
                  {code}
                </option>
              ))}
            </Select>
          </div>

          <p className="text-sm text-muted-foreground">
            Timezone: <span className="text-foreground">{timezone}</span> — invoices are
            evaluated as overdue in your own timezone. You can change this in settings.
          </p>

          {createOrganization.isError && (
            <p className="text-sm text-destructive">
              {errorMessage(createOrganization.error)}
            </p>
          )}

          <Button
            type="submit"
            disabled={createOrganization.isPending || name.trim().length === 0}
          >
            {createOrganization.isPending ? "Creating…" : "Create organization"}
          </Button>
        </form>
      </Card>

      <Card className="mt-4">
        <CardTitle>Next: connect QuickBooks</CardTitle>
        <CardDescription className="mt-2">
          Once your organization exists, Chase imports your customers, invoices, and payments
          from QuickBooks. You will never type an invoice into Chase.
        </CardDescription>
      </Card>
    </div>
  );
}
