"use client";

/**
 * One customer: what they owe, and how they behave when it is due.
 *
 * The money position is computed live from invoice rows and shown per currency.
 * The cached totals beside it are **organization currency only** — they are
 * single-valued columns and cannot represent a multi-currency customer — so the
 * currency is stated rather than implied (decision D1).
 */

import Link from "next/link";
import { useParams } from "next/navigation";
import * as React from "react";

import { Badge } from "@/components/ui/badge";
import { Card, CardDescription, CardTitle } from "@/components/ui/card";
import { Metric, UnknownMetric } from "@/components/ui/metric";
import { Money } from "@/components/ui/money";
import { Table, TBody, TD, TH, THead, TR } from "@/components/ui/table";
import { useCustomer, useCustomerInvoices, useCustomerPayments } from "@/lib/api";
import {
  customerSince,
  delayInWords,
  formatDate,
  labelForState,
  lateness,
  metricUnavailable,
  reliabilityBand,
  toneFor,
} from "@/lib/receivables";
import type { CollectionState } from "@/lib/receivables";

export default function CustomerDetailPage() {
  const params = useParams<{ id: string }>();
  const customerId = params.id ?? "";

  const { data: customer, isPending, isError } = useCustomer(customerId);
  const { data: invoices } = useCustomerInvoices(customerId);
  const { data: payments } = useCustomerPayments(customerId);

  if (isPending) return <CardDescription>Loading…</CardDescription>;
  if (isError || customer === undefined) {
    return (
      <Card>
        <CardTitle>Customer not found</CardTitle>
        <CardDescription className="mt-2">
          <Link href="/customers" className="underline">
            Back to customers
          </Link>
        </CardDescription>
      </Card>
    );
  }

  const band = reliabilityBand(customer.payment_reliability_score);
  const delay = delayInWords(customer.average_payment_delay_days);
  const since = customerSince(
    customer.customer_since,
    customer.statistics.first_invoice_date,
  );

  return (
    <div className="grid gap-6">
      <div>
        <h1 className="flex flex-wrap items-center gap-3 text-2xl font-semibold tracking-tight">
          {customer.name}
          {customer.is_new && <Badge tone="positive">New</Badge>}
        </h1>
        <p className="mt-2 text-sm text-muted-foreground">
          {[customer.company_name, customer.email, customer.phone]
            .filter((value) => value !== null && value !== customer.name)
            .join(" · ") || "No contact details on record"}
        </p>
        {since !== null && (
          <p className="mt-1 text-sm text-muted-foreground">
            {/* Says which date it used: the provider's own creation time and
                "we first invoiced them then" are different claims. */}
            Customer since {formatDate(since.date)}
            {since.basis === "first-invoice" && " (first invoice on record)"}
          </p>
        )}
      </div>

      {/* Live from invoice rows, per currency — never a cached or converted total. */}
      <Card>
        <CardTitle>Current position</CardTitle>
        {customer.position.length === 0 ? (
          <CardDescription className="mt-2">Nothing outstanding.</CardDescription>
        ) : (
          <div className="mt-4 grid gap-6">
            {customer.position.map((row) => (
              <div key={row.currency} className="grid gap-6 sm:grid-cols-3">
                <Metric
                  label={`Outstanding (${row.currency})`}
                  amount={row.outstanding}
                  currency={row.currency}
                  hint={`${row.open_count} open`}
                />
                <Metric
                  label={`Overdue (${row.currency})`}
                  amount={row.overdue}
                  currency={row.currency}
                  hint={`${row.overdue_count} overdue`}
                />
              </div>
            ))}
          </div>
        )}
      </Card>

      <Card>
        <CardTitle>Invoice history</CardTitle>
        <div className="mt-4 grid gap-4 sm:grid-cols-5">
          {(
            [
              ["Total invoices", customer.statistics.total_invoices],
              ["Paid", customer.statistics.paid_invoices],
              ["Partially paid", customer.statistics.partially_paid_invoices],
              ["Still outstanding", customer.statistics.open_invoices],
              ["Overdue", customer.statistics.overdue_invoices],
            ] as const
          ).map(([label, value]) => (
            <div key={label} className="flex flex-col gap-1">
              <span className="text-xs uppercase tracking-wide text-muted-foreground">
                {label}
              </span>
              <span className="text-xl font-semibold tabular-nums">{value}</span>
            </div>
          ))}
        </div>
        <CardDescription className="mt-4">
          First invoice {formatDate(customer.statistics.first_invoice_date, "not on record")}
          {" · "}
          most recent {formatDate(customer.statistics.last_invoice_date, "not on record")}
        </CardDescription>
      </Card>

      <Card>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <CardTitle>Payment behaviour</CardTitle>
          {customer.metrics_computed_at !== null && (
            <span className="text-xs text-muted-foreground">
              Computed {new Date(customer.metrics_computed_at).toLocaleString()}
            </span>
          )}
        </div>

        {customer.payment_reliability_score === null ? (
          <div className="mt-4 grid gap-3">
            <UnknownMetric
              label="Reliability"
              unavailableLabel={metricUnavailable(customer.paid_invoice_count)}
            />
            <CardDescription>
              Chase needs three completed invoices before it will state how a customer
              pays. Below that, any average would be invented rather than measured.
            </CardDescription>
          </div>
        ) : (
          <div className="mt-4 grid gap-4 sm:grid-cols-3">
            <div className="flex flex-col gap-1">
              <span className="text-xs uppercase tracking-wide text-muted-foreground">
                Reliability
              </span>
              <span className="flex items-center gap-2">
                <span className="text-2xl font-semibold">
                  {customer.payment_reliability_score}
                </span>
                <Badge tone={band.tone}>{band.label}</Badge>
              </span>
            </div>
            <div className="flex flex-col gap-1">
              <span className="text-xs uppercase tracking-wide text-muted-foreground">
                Typical timing
              </span>
              <span className="text-sm">{delay ?? "Unknown"}</span>
              {customer.payment_delay_stddev_days !== null && (
                <span className="text-xs text-muted-foreground">
                  ±{Number(customer.payment_delay_stddev_days).toFixed(1)} days variation
                </span>
              )}
            </div>
            <div className="flex flex-col gap-1">
              <span className="text-xs uppercase tracking-wide text-muted-foreground">
                Last payment
              </span>
              <span className="text-sm">
                {customer.last_payment_at === null
                  ? "Never paid"
                  : new Date(customer.last_payment_at).toLocaleDateString()}
              </span>
            </div>
          </div>
        )}

        <div className="mt-6 border-t border-border pt-4 text-sm text-muted-foreground">
          {customer.paid_invoice_count} of {customer.invoice_count} invoices paid ·{" "}
          <Money amount={customer.total_invoiced} currency={customer.totals_currency} /> invoiced
          in {customer.totals_currency}
        </div>
      </Card>

      <Card>
        <div className="flex items-center justify-between gap-4">
          <CardTitle>Invoices</CardTitle>
          <Link href={`/invoices?customer_id=${customer.id}`} className="text-sm underline">
            View all
          </Link>
        </div>
        {invoices === undefined ? null : invoices.data.length === 0 ? (
          <CardDescription className="mt-2">No invoices for this customer.</CardDescription>
        ) : (
          <div className="mt-4">
            <Table>
              <THead>
                <TR>
                  <TH>Invoice</TH>
                  <TH>Issued</TH>
                  <TH>Due</TH>
                  <TH>Status</TH>
                  <TH numeric>Amount</TH>
                  <TH numeric>Balance</TH>
                </TR>
              </THead>
              <TBody>
                {invoices.data.map((invoice) => (
                  <TR key={invoice.id}>
                    <TD>
                      <Link href={`/invoices/${invoice.id}`} className="underline">
                        {invoice.invoice_number ?? "—"}
                      </Link>
                    </TD>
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
                    <TD numeric className="text-muted-foreground">
                      <Money amount={invoice.amount} currency={invoice.currency} />
                    </TD>
                    <TD numeric>
                      <Money amount={invoice.balance} currency={invoice.currency} />
                    </TD>
                  </TR>
                ))}
              </TBody>
            </Table>
          </div>
        )}
      </Card>

      <Card>
        <CardTitle>Payments</CardTitle>
        {payments === undefined ? null : payments.data.length === 0 ? (
          <CardDescription className="mt-2">
            No payments recorded from this customer yet.
          </CardDescription>
        ) : (
          <div className="mt-4">
            <Table>
              <THead>
                <TR>
                  <TH>Paid</TH>
                  <TH>Applied to</TH>
                  <TH numeric>Amount</TH>
                </TR>
              </THead>
              <TBody>
                {payments.data.map((payment) => (
                  <TR key={payment.id}>
                    <TD>
                      {payment.paid_at === null
                        ? "Date not recorded"
                        : new Date(payment.paid_at).toLocaleDateString()}
                    </TD>
                    <TD className="text-muted-foreground">
                      {/* An unapplied payment is a credit on account. It is real
                          money and is kept rather than hidden. */}
                      {payment.invoice_number ?? "Unapplied credit"}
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
