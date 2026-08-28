"use client";

/**
 * The customer list answers "who owes me money, and who is slow about it" — so
 * it sorts by outstanding balance, not alphabetically.
 *
 * Most customers on a real ledger have no behavioural metrics at all: below
 * three completed invoices the average delay, its volatility, and the score are
 * all `null`. That is the **default** state of a freshly connected ledger, not
 * an edge case, and it is rendered as words rather than as a dash.
 */

import Link from "next/link";
import * as React from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardDescription } from "@/components/ui/card";
import { EmptyState } from "@/components/ui/empty-state";
import { Input } from "@/components/ui/input";
import { Money } from "@/components/ui/money";
import { Select } from "@/components/ui/select";
import { Table, TBody, TD, TH, THead, TR } from "@/components/ui/table";
import { useCustomers } from "@/lib/api";
import { reliabilityBand } from "@/lib/receivables";

const SORTS = [
  ["-total_outstanding", "Outstanding, highest"],
  ["name", "Name"],
  ["-payment_reliability_score", "Least reliable first"],
  ["-average_payment_delay_days", "Slowest payers first"],
] as const;

export default function CustomersPage() {
  return (
    <React.Suspense fallback={null}>
      <Customers />
    </React.Suspense>
  );
}

function Customers() {
  const [sort, setSort] = React.useState("-total_outstanding");
  const [search, setSearch] = React.useState("");
  const [debounced, setDebounced] = React.useState("");
  const [cursors, setCursors] = React.useState<string[]>([]);

  React.useEffect(() => {
    const timer = setTimeout(() => setDebounced(search), 250);
    return () => clearTimeout(timer);
  }, [search]);

  React.useEffect(() => {
    setCursors([]);
  }, [sort, debounced]);

  const { data, isPending } = useCustomers({
    sort,
    search: debounced || undefined,
    cursor: cursors[cursors.length - 1],
  });

  return (
    <div className="grid gap-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Customers</h1>
        <p className="mt-2 text-sm text-muted-foreground">
          Who owes you money, and how reliably they pay. Payment reliability is
          derived from completed invoices only, and needs at least three before
          Chase will state it. <strong>New</strong> marks a customer Chase first
          saw in the last 24 hours.
        </p>
      </div>

      <Card className="flex flex-wrap items-center gap-4">
        <Select label="Sort" value={sort} onChange={(event) => setSort(event.target.value)}>
          {SORTS.map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </Select>
        <Input
          placeholder="Name, company, or email"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          className="max-w-xs"
          aria-label="Search customers"
        />
      </Card>

      {isPending || data === undefined ? (
        <Card>
          <CardDescription>Loading…</CardDescription>
        </Card>
      ) : data.data.length === 0 ? (
        <EmptyState
          title="No customers match"
          description="Customers arrive with your QuickBooks import. If you have just connected, the first sync may still be running."
        />
      ) : (
        <>
          <Table>
            <THead>
              <TR>
                <TH>Customer</TH>
                <TH numeric>Outstanding</TH>
                <TH numeric>Invoices paid</TH>
                <TH>Payment reliability</TH>
              </TR>
            </THead>
            <TBody>
              {data.data.map((customer) => {
                const band = reliabilityBand(customer.payment_reliability_score);
                return (
                  <TR key={customer.id}>
                    <TD>
                      <Link href={`/customers/${customer.id}`} className="underline">
                        {customer.name}
                      </Link>
                      {customer.is_new && (
                        <Badge tone="positive" className="ml-2">
                          New
                        </Badge>
                      )}
                      {customer.company_name !== null &&
                        customer.company_name !== customer.name && (
                          <span className="ml-2 text-muted-foreground">
                            {customer.company_name}
                          </span>
                        )}
                    </TD>
                    <TD numeric>
                      <Money
                        amount={customer.total_outstanding}
                        currency={customer.totals_currency}
                      />
                    </TD>
                    <TD numeric className="text-muted-foreground">
                      {customer.paid_invoice_count}/{customer.invoice_count} paid
                    </TD>
                    <TD>
                      {customer.payment_reliability_score === null ? (
                        // Words, not a dash: "—" reads as zero, and "we do not
                        // know yet" is a different statement from "bad".
                        <span className="text-sm text-muted-foreground">
                          Not enough history yet
                        </span>
                      ) : (
                        <Badge tone={band.tone}>
                          {band.label} · {customer.payment_reliability_score}/100
                        </Badge>
                      )}
                    </TD>
                  </TR>
                );
              })}
            </TBody>
          </Table>

          <div className="flex items-center gap-3">
            <Button
              variant="secondary"
              size="sm"
              disabled={cursors.length === 0}
              onClick={() => setCursors((stack) => stack.slice(0, -1))}
            >
              Previous
            </Button>
            <Button
              variant="secondary"
              size="sm"
              disabled={data.next_cursor === null}
              onClick={() =>
                setCursors((stack) =>
                  data.next_cursor === null ? stack : [...stack, data.next_cursor],
                )
              }
            >
              Next
            </Button>
          </div>
        </>
      )}
    </div>
  );
}
