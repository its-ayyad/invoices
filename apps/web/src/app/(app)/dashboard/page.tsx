"use client";

/**
 * The dashboard answers one question above the fold: **how much money is at
 * risk, and which invoices are causing it?**
 *
 * Ordering is severity-first rather than chronological, because someone opening
 * this screen is deciding where to spend the next twenty minutes. Every figure
 * carries its as-of time: money presented without one is what people act on and
 * later regret.
 */

import Link from "next/link";
import * as React from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardDescription, CardTitle } from "@/components/ui/card";
import { EmptyState } from "@/components/ui/empty-state";
import { Metric } from "@/components/ui/metric";
import { Money } from "@/components/ui/money";
import { Table, TBody, TD, TH, THead, TR } from "@/components/ui/table";
import { useAging, useAttention, useIntegrations, useMe, useSummary } from "@/lib/api";
import {
  AGING_ORDER,
  GLOSSARY,
  formatDate,
  isZero,
  labelForBucket,
  lateness,
  openFor,
  primaryCurrency,
  toneFor,
} from "@/lib/receivables";
import type { CollectionState } from "@/lib/receivables";

export default function DashboardPage() {
  const { data: me } = useMe();
  const { data: integrations, isPending: integrationsPending } = useIntegrations();
  const { data: summary, isPending: summaryPending } = useSummary();
  const { data: aging } = useAging();
  const { data: attention } = useAttention(10);

  const connection = integrations?.accounting ?? null;

  return (
    <div className="grid gap-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">
          {me?.organization?.name ?? "Dashboard"}
        </h1>
        <p className="mt-2 text-sm text-muted-foreground">
          What you are owed, and what needs chasing.
        </p>
      </div>

      {integrationsPending || summaryPending ? (
        <Card>
          <CardDescription>Loading your receivables…</CardDescription>
        </Card>
      ) : connection === null ? (
        <EmptyState
          title="No ledger connected yet"
          description="Chase reads your invoices from the accounting system you already use. Connect QuickBooks and your receivables appear here — you never type an invoice into Chase."
          action={
            <Link href="/settings/integrations">
              <Button>Connect QuickBooks</Button>
            </Link>
          }
        />
      ) : connection.last_synced_at === null ? (
        <EmptyState
          title="Your first import is still running"
          description="We are reading your customers, invoices, and payments from QuickBooks. This page fills in as soon as it finishes."
          action={
            <Link href="/settings/integrations">
              <Button variant="secondary">View sync status</Button>
            </Link>
          }
        />
      ) : (summary?.currencies.length ?? 0) === 0 ? (
        <EmptyState
          title="Nothing outstanding"
          description="Your ledger is connected and synced, and no invoice currently has a balance owing. Nothing to chase — which is the good outcome."
        />
      ) : (
        <Receivables summary={summary!} aging={aging} attention={attention} />
      )}
    </div>
  );
}

function Receivables({
  summary,
  aging,
  attention,
}: {
  summary: NonNullable<ReturnType<typeof useSummary>["data"]>;
  aging: ReturnType<typeof useAging>["data"];
  attention: ReturnType<typeof useAttention>["data"];
}) {
  const primary = primaryCurrency(summary.currencies, summary.organization_currency);
  if (primary === null) return null;

  const others = summary.currencies.filter((row) => row.currency !== primary.currency);
  const agingRow = aging?.currencies.find((row) => row.currency === primary.currency);
  const stale = isStale(summary.last_synced_at);

  return (
    <>
      {/* 1 — money at risk */}
      <Card className="grid gap-6">
        <div className="grid gap-6 sm:grid-cols-3">
          <Metric
            label="Outstanding"
            amount={primary.outstanding}
            currency={primary.currency}
            hint={`${primary.open_count} open ${primary.open_count === 1 ? "invoice" : "invoices"} — ${GLOSSARY.outstanding}`}
          />
          <Metric
            label="Overdue"
            amount={primary.overdue}
            currency={primary.currency}
            hint={
              primary.overdue_count === 0
                ? "Nothing overdue — every open invoice is still within its due date"
                : `${primary.overdue_count} ${primary.overdue_count === 1 ? "invoice" : "invoices"} past the due date`
            }
          />
          <Metric
            label={`Due in ${summary.due_soon_days} days`}
            amount={primary.due_soon}
            currency={primary.currency}
            hint={`${primary.due_soon_count} ${primary.due_soon_count === 1 ? "invoice" : "invoices"} approaching the due date`}
          />
        </div>

        {/* Never summed with the figures above: adding 1,000 USD to 1,000 EUR
            produces 2,000 of nothing, and we have no exchange-rate source. */}
        {others.length > 0 && (
          <div className="border-t border-border pt-4">
            <p className="text-xs uppercase tracking-wide text-muted-foreground">
              Also outstanding, in other currencies
            </p>
            <ul className="mt-2 flex flex-wrap gap-x-6 gap-y-1 text-sm">
              {others.map((row) => (
                <li key={row.currency}>
                  <Money amount={row.outstanding} currency={row.currency} />
                  <span className="ml-2 text-muted-foreground">
                    ({row.overdue_count} overdue)
                  </span>
                </li>
              ))}
            </ul>
          </div>
        )}

        <p className="text-xs text-muted-foreground">
          As of {new Date(summary.as_of).toLocaleDateString()}
          {summary.last_synced_at !== null && (
            <>
              {" · last synced "}
              {new Date(summary.last_synced_at).toLocaleString()}
              {stale && (
                <Badge tone="warning" className="ml-2">
                  Ledger may be out of date
                </Badge>
              )}
            </>
          )}
        </p>
      </Card>

      {/* 2 — aging profile */}
      {agingRow !== undefined && (
        <Card>
          <CardTitle>Aging — how long the overdue money has been overdue</CardTitle>
          <div className="mt-4 grid gap-4 sm:grid-cols-5">
            {AGING_ORDER.map((bucket) => {
              const row = agingRow.buckets.find((b) => b.bucket === bucket);
              if (row === undefined) return null;
              return (
                <div key={bucket} className="flex flex-col gap-1">
                  <span className="text-xs uppercase tracking-wide text-muted-foreground">
                    {labelForBucket(bucket)}
                  </span>
                  <Money
                    amount={row.amount}
                    currency={agingRow.currency}
                    className={
                      isZero(row.amount) ? "text-muted-foreground" : "font-medium"
                    }
                  />
                  <span className="text-xs text-muted-foreground">
                    {row.count} {row.count === 1 ? "invoice" : "invoices"}
                  </span>
                </div>
              );
            })}
          </div>
          <CardDescription className="mt-4">
            {GLOSSARY.aging} Invoices with no due date are counted separately —
            they are unpaid, but nothing was promised, so they are not overdue and
            are excluded from every overdue figure above.
          </CardDescription>
        </Card>
      )}

      {/* 3 — needs attention */}
      <Card>
        <div className="flex items-center justify-between gap-4">
          <CardTitle>Needs attention</CardTitle>
          <Link href="/invoices?status=overdue" className="text-sm underline">
            All overdue
          </Link>
        </div>

        {attention === undefined ? null : attention.data.length === 0 ? (
          <CardDescription className="mt-3">
            Nothing needs chasing right now.
          </CardDescription>
        ) : (
          <div className="mt-4">
            <Table>
              <THead>
                <TR>
                  <TH>Invoice</TH>
                  <TH>Customer</TH>
                  <TH>Issued</TH>
                  <TH>Status</TH>
                  <TH numeric>Balance</TH>
                </TR>
              </THead>
              <TBody>
                {attention.data.map((item) => (
                  <TR key={item.invoice.id}>
                    <TD>
                      <Link href={`/invoices/${item.invoice.id}`} className="underline">
                        {item.invoice.invoice_number ?? "—"}
                      </Link>
                    </TD>
                    <TD>
                      <Link
                        href={`/customers/${item.invoice.customer.id}`}
                        className="underline"
                      >
                        {item.invoice.customer.name}
                      </Link>
                      {item.invoice.customer.is_new && (
                        <Badge tone="positive" className="ml-2">
                          New
                        </Badge>
                      )}
                    </TD>
                    <TD className="whitespace-nowrap text-muted-foreground">
                      {/* How long this has been open, which is a different
                          question from how overdue it is. */}
                      {openFor(item.invoice.issue_date) ?? formatDate(item.invoice.issue_date)}
                    </TD>
                    <TD>
                      {/* Composed here from structured data — the server never
                          sends a sentence. */}
                      <Badge
                        tone={toneFor(item.invoice.collection_state as CollectionState)}
                      >
                        {lateness(item.reason.days_overdue)}
                      </Badge>
                    </TD>
                    <TD numeric>
                      <Money amount={item.reason.balance} currency={item.reason.currency} />
                    </TD>
                  </TR>
                ))}
              </TBody>
            </Table>
          </div>
        )}
      </Card>
    </>
  );
}

/** Older than roughly two sync intervals is worth flagging. */
function isStale(lastSyncedAt: string | null): boolean {
  if (lastSyncedAt === null) return false;
  const hours = (Date.now() - new Date(lastSyncedAt).getTime()) / 3_600_000;
  return hours > 2;
}
