/**
 * Receivables formatting and labelling — pure functions, no React.
 *
 * Kept framework-independent on purpose (decision D5): Phase 3 adds no frontend
 * test dependency, so anything worth asserting has to be callable without a DOM.
 * Component behaviour is covered by the backend contract plus these units.
 *
 * Two rules run through everything here:
 *
 * **Money never becomes a JavaScript number.** The API sends `"12450.0000"` as a
 * string precisely because `Number("12450.0000")` is a lossy step nobody notices
 * until an invoice is large enough. Formatting goes straight from the string.
 *
 * **An unknown metric is words, never a dash.** "—" reads as zero to most
 * people, and "not enough history yet" is a different statement from "0 days".
 */

/** Statuses the collection views understand, mirroring the API's derivation. */
export type CollectionState =
  | "overdue"
  | "due_soon"
  | "open"
  | "paid"
  | "no_due_date"
  | "closed";

export type Tone = "critical" | "warning" | "positive" | "neutral";

/**
 * Format a decimal string as money in its own currency.
 *
 * `Intl.NumberFormat` is given the string parsed only at the final step, and
 * only after we know it is well-formed — an unparseable amount returns the raw
 * string rather than `NaN`, because showing the server's value is always better
 * than showing nonsense where money should be.
 */
export function formatMoney(amount: string, currency: string, locale?: string): string {
  const numeric = Number(amount);
  if (!Number.isFinite(numeric)) return `${amount} ${currency}`;
  try {
    return new Intl.NumberFormat(locale, {
      style: "currency",
      currency,
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    }).format(numeric);
  } catch {
    // An unknown ISO code should not blank the figure out.
    return `${numeric.toFixed(2)} ${currency}`;
  }
}

/** Compare two decimal strings without going through a float. */
export function compareAmounts(a: string, b: string): number {
  const left = BigInt(toMinorUnits(a));
  const right = BigInt(toMinorUnits(b));
  return left === right ? 0 : left < right ? -1 : 1;
}

function toMinorUnits(amount: string): string {
  const [whole, fraction = ""] = amount.split(".");
  const padded = (fraction + "0000").slice(0, 4);
  return `${whole}${padded}`;
}

export function isZero(amount: string): boolean {
  return /^-?0*(\.0*)?$/.test(amount.trim());
}

/** How a collection state should read. */
export function toneFor(state: CollectionState): Tone {
  switch (state) {
    case "overdue":
      return "critical";
    case "due_soon":
      return "warning";
    case "paid":
      return "positive";
    default:
      return "neutral";
  }
}

export function labelForState(state: CollectionState): string {
  switch (state) {
    case "overdue":
      return "Overdue";
    case "due_soon":
      return "Due soon";
    case "open":
      return "Open";
    case "paid":
      return "Paid";
    case "no_due_date":
      return "No due date";
    case "closed":
      return "Closed";
  }
}

/**
 * How late an invoice is, in words.
 *
 * `null` is "no due date on record" — **never** "0 days overdue". The two are
 * different facts and the distinction survives all the way from the database to
 * this string.
 */
export function lateness(daysOverdue: number | null): string {
  if (daysOverdue === null) return "No due date on record";
  if (daysOverdue > 1) return `${daysOverdue} days overdue`;
  if (daysOverdue === 1) return "1 day overdue";
  if (daysOverdue === 0) return "Due today";
  const days = Math.abs(daysOverdue);
  return days === 1 ? "Due tomorrow" : `Due in ${days} days`;
}

/** The aging bucket keys the API returns, in the order they should be shown. */
export const AGING_ORDER = ["1_30", "31_60", "61_90", "90_plus", "no_due_date"] as const;

export function labelForBucket(bucket: string): string {
  switch (bucket) {
    case "1_30":
      return "1–30 days";
    case "31_60":
      return "31–60 days";
    case "61_90":
      return "61–90 days";
    case "90_plus":
      return "90+ days";
    case "no_due_date":
      return "No due date";
    default:
      return bucket;
  }
}

/**
 * What to show where a behavioural metric would go.
 *
 * The copy is deliberately fixed and says what is missing. "Not enough payment
 * history yet" is a statement about our data; "pays on time" would be a
 * fabricated claim about a third party, and AI.md §2.1 turns on that difference.
 */
export function metricUnavailable(paidInvoiceCount: number, required = 3): string {
  const remaining = Math.max(required - paidInvoiceCount, 0);
  if (remaining === 0) return "Not enough payment history yet";
  const plural = remaining === 1 ? "invoice" : "invoices";
  return `Not enough payment history yet — ${remaining} more paid ${plural} needed`;
}

/** Reliability presented as a band, so a bare number is never the whole story. */
export function reliabilityBand(score: number | null): { label: string; tone: Tone } {
  if (score === null) return { label: "Unknown", tone: "neutral" };
  if (score >= 85) return { label: "Reliable", tone: "positive" };
  if (score >= 60) return { label: "Mixed", tone: "warning" };
  return { label: "Unreliable", tone: "critical" };
}

/**
 * Average delay in words, keeping the sign.
 *
 * A customer who reliably pays early is a real and useful fact, so a negative
 * average is rendered as early rather than clamped away.
 */
export function delayInWords(averageDays: string | null): string | null {
  if (averageDays === null) return null;
  const value = Number(averageDays);
  if (!Number.isFinite(value)) return null;
  const rounded = Math.round(Math.abs(value));
  if (rounded === 0) return "Pays on the due date";
  const unit = rounded === 1 ? "day" : "days";
  return value > 0 ? `Pays ${rounded} ${unit} late on average` : `Pays ${rounded} ${unit} early on average`;
}

/** Pick the figure to headline when a ledger holds several currencies. */
export function primaryCurrency<T extends { currency: string }>(
  rows: readonly T[],
  organizationCurrency: string,
): T | null {
  if (rows.length === 0) return null;
  return rows.find((row) => row.currency === organizationCurrency) ?? rows[0]!;
}

// --- Phase 3.5 -------------------------------------------------------------

/** Plain-language definitions the dashboard shows beside each figure. */
export const GLOSSARY = {
  outstanding: "All money customers still owe you.",
  open: "Invoices with a positive unpaid balance.",
  overdue: "Open invoices whose due date has passed.",
  dueSoon: "Open invoices approaching their due date.",
  aging: "How the overdue money splits by how long it has been overdue.",
} as const;

/** A date rendered plainly, or an explicit absence — never a silent blank. */
export function formatDate(value: string | null, absent = "—"): string {
  if (value === null) return absent;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return absent;
  return parsed.toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

/**
 * How long an invoice has been outstanding, from its issue date.
 *
 * Distinct from `lateness`: an invoice can be open for months without being
 * overdue at all, and a collector wants both numbers.
 */
export function openFor(issueDate: string | null, now: Date = new Date()): string | null {
  if (issueDate === null) return null;
  const issued = new Date(issueDate);
  if (Number.isNaN(issued.getTime())) return null;
  const days = Math.floor((now.getTime() - issued.getTime()) / 86_400_000);
  if (days < 0) return null;
  if (days === 0) return "Issued today";
  if (days === 1) return "Open 1 day";
  if (days < 60) return `Open ${days} days`;
  const months = Math.floor(days / 30);
  return `Open ~${months} months`;
}

/**
 * "Customer since", preferring the provider's own creation date.
 *
 * Falls back to the first invoice we hold, and says which it used — the two are
 * different claims and conflating them would overstate what we know. Returns
 * `null` when neither exists rather than inventing a date.
 */
export function customerSince(
  providerCreatedAt: string | null,
  firstInvoiceDate: string | null,
): { date: string; basis: "provider" | "first-invoice" } | null {
  if (providerCreatedAt !== null) return { date: providerCreatedAt, basis: "provider" };
  if (firstInvoiceDate !== null) return { date: firstInvoiceDate, basis: "first-invoice" };
  return null;
}

/** Whether a sync job is still worth polling. Mirrors `isSyncJobActive`. */
export function syncProgressLabel(
  status: string | null | undefined,
  records: number,
): string {
  switch (status) {
    case "QUEUED":
      return "Import queued…";
    case "RUNNING":
      return records === 0
        ? "Importing…"
        : `Importing… ${records.toLocaleString()} records so far`;
    case "SUCCEEDED":
      return `Import complete — ${records.toLocaleString()} records`;
    case "PARTIAL":
      return `Import partly finished — ${records.toLocaleString()} records`;
    case "FAILED":
      return "Import failed";
    default:
      return "";
  }
}
