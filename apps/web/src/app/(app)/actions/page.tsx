"use client";

/**
 * The Action Center: **what should I do about this invoice, and why?**
 *
 * One card per pending recommendation, and every card answers three questions
 * before it asks for a decision — what Chase suggests, what it observed, and
 * where the words in the draft came from.
 *
 * Two rules shape this screen, and both are product safety rather than styling:
 *
 * **Nothing here generates.** Opening or refreshing this page is a read. A user
 * cannot spend their organization's AI budget by pressing F5, because generation
 * happens in a background worker and this only reads what it wrote.
 *
 * **Provenance is never hidden.** A deterministic template and a model-written
 * draft are labelled differently, and a recommendation the rules made alone says
 * so. Approving a template while believing an AI tailored it is a small
 * deception, and the label is what prevents it.
 */

import Link from "next/link";
import * as React from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardDescription, CardTitle } from "@/components/ui/card";
import { EmptyState } from "@/components/ui/empty-state";
import { Money } from "@/components/ui/money";
import {
  useApproveRecommendation,
  useRecommendations,
  useResolveRecommendation,
} from "@/lib/api";
import type { Recommendation } from "@/lib/api";
import {
  actionLabel,
  confidenceLabel,
  draftProvenance,
  isSendingAction,
  overdueLabel,
  reasonLabel,
  reasonTone,
  sourceDetail,
  sourceLabel,
  urgencyTone,
} from "@/lib/recommendations";

export default function ActionsPage() {
  const { data, isPending, isError } = useRecommendations();

  return (
    <div className="grid gap-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Action center</h1>
        <p className="mt-1 text-sm text-muted-foreground">
          What Chase suggests doing next, and the reasoning behind each suggestion.
          Nothing is sent to a customer until you approve it.
        </p>
      </div>

      {data?.ai_enabled === false ? <AiDisabledNotice reason={data.ai_disabled_reason} /> : null}
      {data?.budget_exhausted ? <BudgetNotice /> : null}

      {isPending ? <Card>Loading…</Card> : null}

      {isError ? (
        <Card>
          <CardDescription>
            We could not load your recommendations. Refresh to try again.
          </CardDescription>
        </Card>
      ) : null}

      {data !== undefined && data.data.length === 0 ? (
        <EmptyState
          title="Nothing needs your attention"
          description={
            "No invoice currently has a pending recommendation. Chase reviews your " +
            "ledger each morning and anything that needs a decision will appear here."
          }
          action={
            <Link
              href="/invoices"
              className="inline-flex h-10 items-center rounded-[var(--radius)] border border-border px-4 text-sm font-medium hover:bg-muted"
            >
              Browse invoices
            </Link>
          }
        />
      ) : null}

      {data?.data.map((recommendation) => (
        <RecommendationCard key={recommendation.id} recommendation={recommendation} />
      ))}
    </div>
  );
}

/**
 * AI is off — the default, and not an error.
 *
 * The deterministic receivables product works without a model, so this says
 * what is missing rather than presenting it as a failure.
 */
function AiDisabledNotice({ reason }: { reason: string | null | undefined }) {
  const explanation =
    reason === "free_tier_refused_outside_development"
      ? "A development-tier AI key is configured, which Chase will not use with real customer data."
      : reason === "gemini_api_key_absent"
        ? "No AI provider key is configured."
        : "AI analysis is switched off for this deployment.";

  return (
    <Card className="border-amber-500/40 bg-amber-500/5">
      <CardTitle className="text-base">Recommendations are rules-only</CardTitle>
      <CardDescription className="mt-2">
        {explanation} Chase still decides what is safe to do about each invoice using
        your collection rules — it simply does not add AI judgement on top.
      </CardDescription>
    </Card>
  );
}

function BudgetNotice() {
  return (
    <Card className="border-amber-500/40 bg-amber-500/5">
      <CardTitle className="text-base">This month&rsquo;s AI budget is used up</CardTitle>
      <CardDescription className="mt-2">
        Some recommendations below were made by your collection rules alone. They are
        still safe to act on — they simply have no AI analysis behind them.
      </CardDescription>
    </Card>
  );
}

function RecommendationCard({ recommendation }: { recommendation: Recommendation }) {
  const approve = useApproveRecommendation();
  const skip = useResolveRecommendation("skip");
  const dismiss = useResolveRecommendation("dismiss");

  const [editing, setEditing] = React.useState(false);
  const [subject, setSubject] = React.useState(recommendation.draft?.subject ?? "");
  const [body, setBody] = React.useState(recommendation.draft?.body ?? "");

  const busy = approve.isPending || skip.isPending || dismiss.isPending;
  const sends = isSendingAction(recommendation.action);
  const confidence = confidenceLabel(recommendation.source, recommendation.confidence);

  return (
    <Card className="grid gap-4">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <CardTitle className="text-base">{actionLabel(recommendation.action)}</CardTitle>
          <CardDescription className="mt-1">
            <Link
              href={`/invoices/${recommendation.invoice_id}`}
              className="underline underline-offset-2"
            >
              {recommendation.invoice?.invoice_number
                ? `Invoice ${recommendation.invoice.invoice_number}`
                : "Invoice"}
            </Link>{" "}
            · {recommendation.customer_name}
          </CardDescription>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Badge tone={urgencyTone(recommendation.urgency)}>{recommendation.urgency}</Badge>
          <Badge tone="neutral">{sourceLabel(recommendation.source)}</Badge>
          {confidence !== null ? <Badge tone="neutral">{confidence}</Badge> : null}
        </div>
      </header>

      <Evidence recommendation={recommendation} />

      <p className="text-sm text-muted-foreground">{recommendation.reason_summary}</p>

      {sends && recommendation.draft !== null && recommendation.draft !== undefined ? (
        <Draft
          draft={recommendation.draft}
          editing={editing}
          subject={subject}
          body={body}
          onSubject={setSubject}
          onBody={setBody}
          onEdit={() => setEditing(true)}
        />
      ) : null}

      <footer className="flex flex-wrap items-center gap-2">
        <Button
          disabled={busy}
          onClick={() =>
            approve.mutate({
              id: recommendation.id,
              // Only send what the user actually changed; an untouched draft is
              // approved as drafted rather than as an "edit" that happens to match.
              subject: editing ? subject : undefined,
              body: editing ? body : undefined,
            })
          }
        >
          {sends ? "Approve and queue" : "Approve"}
        </Button>
        <Button variant="secondary" disabled={busy} onClick={() => skip.mutate(recommendation.id)}>
          Skip for now
        </Button>
        <Button variant="ghost" disabled={busy} onClick={() => dismiss.mutate(recommendation.id)}>
          Dismiss
        </Button>
        {sends ? (
          <span className="ml-auto text-xs text-muted-foreground">
            Approving records your decision. Chase does not send email yet.
          </span>
        ) : null}
      </footer>

      {approve.isError || skip.isError || dismiss.isError ? (
        <p className="text-sm text-destructive">
          That did not go through. Refresh and try again.
        </p>
      ) : null}
    </Card>
  );
}

/**
 * The facts the decision was made from — a snapshot, not today's ledger.
 *
 * Showing current figures beside an earlier decision would make a correct
 * decision look wrong, so this renders exactly what was recorded at the time.
 */
function Evidence({ recommendation }: { recommendation: Recommendation }) {
  const evidence = recommendation.evidence;
  // The generated client types array fields as optional; an absent list and an
  // empty one mean the same thing here.
  const skippedRules = evidence.skipped_rules ?? [];

  return (
    <div className="grid gap-3 rounded-[var(--radius)] border border-border bg-muted/40 p-3">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
        {evidence.balance !== null && evidence.balance !== undefined ? (
          <span>
            <span className="text-muted-foreground">Outstanding </span>
            <Money
              amount={evidence.balance}
              currency={evidence.currency ?? "USD"}
              className="font-medium"
            />
          </span>
        ) : null}
        <span className="text-muted-foreground">{overdueLabel(evidence.days_overdue)}</span>
        {evidence.is_partially_paid ? (
          <span className="text-muted-foreground">Partly paid</span>
        ) : null}
      </div>

      <div className="flex flex-wrap gap-2">
        {recommendation.reason_codes.map((code) => (
          <Badge key={code} tone={reasonTone(code)}>
            {reasonLabel(code)}
          </Badge>
        ))}
      </div>

      <p className="text-xs text-muted-foreground">
        {sourceDetail(recommendation.source, recommendation.reason_codes)}
      </p>

      {skippedRules.length > 0 ? (
        <details className="text-xs text-muted-foreground">
          <summary className="cursor-pointer">Rules Chase could not apply</summary>
          <ul className="mt-1 list-disc pl-4">
            {skippedRules.map((rule) => (
              <li key={rule}>{rule}</li>
            ))}
          </ul>
        </details>
      ) : null}
    </div>
  );
}

function Draft({
  draft,
  editing,
  subject,
  body,
  onSubject,
  onBody,
  onEdit,
}: {
  draft: NonNullable<Recommendation["draft"]>;
  editing: boolean;
  subject: string;
  body: string;
  onSubject: (value: string) => void;
  onBody: (value: string) => void;
  onEdit: () => void;
}) {
  const provenance = draftProvenance(draft.guard_outcome, draft.guard_violations ?? []);

  return (
    <div className="grid gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={provenance.tone}>{provenance.label}</Badge>
        <span className="text-xs text-muted-foreground">{provenance.detail}</span>
      </div>

      {editing ? (
        <div className="grid gap-2">
          <input
            className="h-10 rounded-[var(--radius)] border border-border bg-background px-3 text-sm"
            value={subject}
            onChange={(event) => onSubject(event.target.value)}
            aria-label="Subject"
          />
          <textarea
            className="min-h-40 rounded-[var(--radius)] border border-border bg-background p-3 text-sm"
            value={body}
            onChange={(event) => onBody(event.target.value)}
            aria-label="Message"
          />
        </div>
      ) : (
        <div className="rounded-[var(--radius)] border border-border p-3">
          <p className="text-sm font-medium">{draft.subject}</p>
          <p className="mt-2 whitespace-pre-wrap text-sm text-muted-foreground">{draft.body}</p>
          <Button variant="ghost" size="sm" className="mt-2 -ml-3" onClick={onEdit}>
            Edit before approving
          </Button>
        </div>
      )}
    </div>
  );
}
