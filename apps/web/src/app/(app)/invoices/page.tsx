"use client";

/**
 * The invoice list: filter, search, sort, page.
 *
 * Lateness is never re-derived here. `days_overdue` and `collection_state` come
 * from the server already computed, because two clients deriving the same
 * predicate independently is how a web app and a later mobile app end up
 * disagreeing about which invoices are late.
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
import { useInvoices } from "@/lib/api";
import { formatDate, labelForState, lateness, toneFor } from "@/lib/receivables";
import type { CollectionState } from "@/lib/receivables";

const STATUSES = [
  ["all", "All"],
  ["open", "Open"],
  ["overdue", "Overdue"],
  ["due_soon", "Due soon"],
  ["no_due_date", "No due date"],
  ["paid", "Paid"],
] as const;

/**
 * The list opens on what is still owed, not on everything ever invoiced.
 *
 * Sorted by due date ascending, `all` leads with the oldest due dates — which on
 * any established ledger are long-settled invoices. That is the correct answer
 * to "show me everything, oldest first" and the wrong first screen for a
 * collections product: the work is the unpaid rows.
 *
 * `All` remains one click away in the filter, and still includes paid invoices.
 */
const DEFAULT_STATUS = "open";
const DEFAULT_SORT = "due_date";

const SORTS = [
  ["due_date", "Due date, soonest"],
  ["-due_date", "Due date, latest"],
  ["-balance", "Balance, highest"],
  ["balance", "Balance, lowest"],
  ["-issue_date", "Recently issued"],
] as const;

export default function InvoicesPage() {
  return (
    <React.Suspense fallback={null}>
      <Invoices />
    </React.Suspense>
  );
}

function Invoices() {
  const [status, setStatus] = React.useState<string>(DEFAULT_STATUS);
  const [sort, setSort] = React.useState<string>(DEFAULT_SORT);
  const [search, setSearch] = React.useState("");
  const [debounced, setDebounced] = React.useState("");
  // Cursors are a stack so "previous" works without offset pagination.
  const [cursors, setCursors] = React.useState<string[]>([]);

  React.useEffect(() => {
    const timer = setTimeout(() => setDebounced(search), 250);
    return () => clearTimeout(timer);
  }, [search]);

  // Any filter change invalidates the position in the result set — a cursor
  // minted under one query does not describe a place in another.
  React.useEffect(() => {
    setCursors([]);
  }, [status, sort, debounced]);

  const cursor = cursors[cursors.length - 1];
  const { data, isPending, isError } = useInvoices({
    status,
    sort,
    search: debounced || undefined,
    cursor,
  });

  return (
    <div className="grid gap-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Invoices</h1>
        <p className="mt-2 text-sm text-muted-foreground">
          Read from your accounting system. Amounts and payment status are always
          QuickBooks&apos;s — Chase never edits them.
        </p>
      </div>

      <Card className="flex flex-wrap items-center gap-4">
        <Select
          label="Show"
          value={status}
          onChange={(event) => setStatus(event.target.value)}
        >
          {STATUSES.map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </Select>
        <Select label="Sort" value={sort} onChange={(event) => setSort(event.target.value)}>
          {SORTS.map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </Select>
        <Input
          placeholder="Invoice number or customer"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          className="max-w-xs"
          aria-label="Search invoices"
        />
      </Card>

      {isError ? (
        <Card>
          <CardDescription>We could not load your invoices. Refresh to try again.</CardDescription>
        </Card>
      ) : isPending || data === undefined ? (
        <Card>
          <CardDescription>Loading…</CardDescription>
        </Card>
      ) : data.data.length === 0 ? (
        <EmptyState
          title="No invoices match"
          description={
            // Compared against the default rather than a literal: with the
            // default now `open`, testing against `"all"` would tell someone
            // with an empty ledger to widen filters they never narrowed.
            debounced || status !== DEFAULT_STATUS
              ? "Nothing here with those filters. Try widening them."
              : "Nothing is currently outstanding. Choose All to see paid invoices."
          }
        />
      ) : (
        <>
          <Table>
            <THead>
              <TR>
                <TH>Invoice</TH>
                <TH>Customer</TH>
                <TH>Issued</TH>
                <TH>Due</TH>
                <TH>Status</TH>
                <TH numeric>Balance</TH>
              </TR>
            </THead>
            <TBody>
              {data.data.map((invoice) => (
                <TR key={invoice.id}>
                  <TD>
                    <Link href={`/invoices/${invoice.id}`} className="underline">
                      {invoice.invoice_number ?? "—"}
                    </Link>
                  </TD>
                  <TD>
                    <Link href={`/customers/${invoice.customer.id}`} className="underline">
                      {invoice.customer.name}
                    </Link>
                    {invoice.customer.is_new && (
                      <Badge tone="positive" className="ml-2">
                        New
                      </Badge>
                    )}
                  </TD>
                  {/* The provider's own issue date, not when Chase imported it. */}
                  <TD className="text-muted-foreground whitespace-nowrap">
                    {formatDate(invoice.issue_date)}
                  </TD>
                  <TD className="text-muted-foreground whitespace-nowrap">
                    {lateness(invoice.days_overdue)}
                  </TD>
                  <TD>
                    <Badge tone={toneFor(invoice.collection_state as CollectionState)}>
                      {labelForState(invoice.collection_state as CollectionState)}
                    </Badge>
                  </TD>
                  <TD numeric>
                    <Money amount={invoice.balance} currency={invoice.currency} />
                  </TD>
                </TR>
              ))}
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
