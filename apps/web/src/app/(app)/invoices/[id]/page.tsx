"use client";

/**
 * One invoice, its customer, and the payments allocated against it.
 *
 * `balance` and `amount_paid` are both shown, and neither is presented as
 * deriving from the other: the provider owns `balance` (invariant I1), and
 * `amount_paid` is merely the sum of allocations we know about. After a credit
 * note or a write-off they legitimately disagree.
 */

import Link from "next/link";
import { useParams } from "next/navigation";
import * as React from "react";

import { Badge } from "@/components/ui/badge";
import { Card, CardDescription, CardTitle } from "@/components/ui/card";
import { Metric } from "@/components/ui/metric";
import { Money } from "@/components/ui/money";
import { Table, TBody, TD, TH, THead, TR } from "@/components/ui/table";
import { useInvoice } from "@/lib/api";
import { labelForState, lateness, metricUnavailable, toneFor } from "@/lib/receivables";
import type { CollectionState } from "@/lib/receivables";

export default function InvoiceDetailPage() {
  const params = useParams<{ id: string }>();
  const { data: invoice, isPending, isError } = useInvoice(params.id ?? "");

  if (isPending) {
    return <CardDescription>Loading…</CardDescription>;
  }
  if (isError || invoice === undefined) {
    return (
      <Card>
        <CardTitle>Invoice not found</CardTitle>
        <CardDescription className="mt-2">
          It may have been removed in QuickBooks. <Link href="/invoices" className="underline">
            Back to invoices
          </Link>
        </CardDescription>
      </Card>
    );
  }

  const state = invoice.collection_state as CollectionState;

  return (
    <div className="grid gap-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">
            Invoice {invoice.invoice_number ?? "—"}
          </h1>
          <p className="mt-2 text-sm text-muted-foreground">
            <Link href={`/customers/${invoice.customer.id}`} className="underline">
              {invoice.customer.name}
            </Link>
            {" · "}
            {lateness(invoice.days_overdue)}
          </p>
        </div>
        <Badge tone={toneFor(state)}>{labelForState(state)}</Badge>
      </div>

      <Card className="grid gap-6 sm:grid-cols-3">
        <Metric label="Balance owing" amount={invoice.balance} currency={invoice.currency} />
        <Metric label="Invoice total" amount={invoice.amount} currency={invoice.currency} />
        <Metric
          label="Payments received"
          amount={invoice.amount_paid}
          currency={invoice.currency}
          hint="Sum of allocations we have imported"
        />
      </Card>

      <Card>
        <CardTitle>Dates</CardTitle>
        <dl className="mt-4 grid gap-4 sm:grid-cols-3 text-sm">
          <div>
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Issued</dt>
            <dd className="mt-1">
              {invoice.issue_date === null
                ? "Not recorded"
                : new Date(invoice.issue_date).toLocaleDateString()}
            </dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Due</dt>
            {/* null is "no due date on record" — never rendered as a date or a zero. */}
            <dd className="mt-1">
              {invoice.due_date === null
                ? "No due date on record"
                : new Date(invoice.due_date).toLocaleDateString()}
            </dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">
              Last synced
            </dt>
            <dd className="mt-1">
              {invoice.last_synced_at === null
                ? "—"
                : new Date(invoice.last_synced_at).toLocaleString()}
            </dd>
          </div>
        </dl>
      </Card>

      <Card>
        <CardTitle>Customer</CardTitle>
        <div className="mt-4 grid gap-4 sm:grid-cols-2 text-sm">
          <div>
            <p className="font-medium">{invoice.customer.name}</p>
            {invoice.customer.email !== null && (
              <p className="text-muted-foreground">{invoice.customer.email}</p>
            )}
          </div>
          <div>
            {invoice.customer.payment_reliability_score === null ? (
              <p className="text-muted-foreground">{metricUnavailable(0)}</p>
            ) : (
              <p>
                Payment reliability{" "}
                <span className="font-medium">
                  {invoice.customer.payment_reliability_score}/100
                </span>
              </p>
            )}
          </div>
        </div>
      </Card>

      <Card>
        <CardTitle>Payments</CardTitle>
        {invoice.payments.length === 0 ? (
          <CardDescription className="mt-2">
            No payments have been recorded against this invoice.
          </CardDescription>
        ) : (
          <div className="mt-4">
            <Table>
              <THead>
                <TR>
                  <TH>Paid</TH>
                  <TH numeric>Amount</TH>
                </TR>
              </THead>
              <TBody>
                {invoice.payments.map((payment) => (
                  <TR key={payment.id}>
                    <TD>
                      {payment.paid_at === null
                        ? "Date not recorded"
                        : new Date(payment.paid_at).toLocaleDateString()}
                    </TD>
                    <TD numeric>
                      <Money amount={payment.amount} currency={payment.currency} />
                    </TD>
                  </TR>
                ))}
              </TBody>
            </Table>
          </div>
        )}
      </Card>
    </div>
  );
}
