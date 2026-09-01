/**
 * Turning recommendation codes into words — pure functions, no React.
 *
 * The API returns codes, never sentences. That is deliberate on the server's
 * side, and this is where the sentences live, so phrasing can change without an
 * API version and so every string worth asserting is testable without a DOM.
 *
 * Two rules run through everything here:
 *
 * **Say what is unknown, never imply zero.** `NO_PAYMENT_HISTORY` reads as "not
 * enough history yet", not as "pays on time". The backend keeps `null` and
 * `0` distinct all the way to the client precisely so this layer can too.
 *
 * **Provenance is not decoration.** A draft written by a template and a draft
 * written by a model must not look alike, because a user approving the first
 * while believing the second has been quietly misled.
 */

import type { Tone } from "./receivables";

export type ActionCode =
  | "NO_ACTION"
  | "SEND_FRIENDLY_REMINDER"
  | "SEND_PROFESSIONAL_REMINDER"
  | "SEND_FIRM_REMINDER"
  | "PAUSE_COLLECTION"
  | "FLAG_DISPUTE"
  | "FLAG_PAYMENT_PROMISE"
  | "REQUEST_OWNER_REVIEW";

const ACTION_LABELS: Record<ActionCode, string> = {
  NO_ACTION: "No action needed",
  SEND_FRIENDLY_REMINDER: "Send a friendly reminder",
  SEND_PROFESSIONAL_REMINDER: "Send a reminder",
  SEND_FIRM_REMINDER: "Send a firm reminder",
  PAUSE_COLLECTION: "Pause chasing",
  FLAG_DISPUTE: "Flag as disputed",
  FLAG_PAYMENT_PROMISE: "Flag a payment promise",
  REQUEST_OWNER_REVIEW: "Needs your review",
};

export function actionLabel(action: string): string {
  return ACTION_LABELS[action as ActionCode] ?? humanise(action);
}

/** Whether this action puts a message in front of a customer. */
export function isSendingAction(action: string): boolean {
  return (
    action === "SEND_FRIENDLY_REMINDER" ||
    action === "SEND_PROFESSIONAL_REMINDER" ||
    action === "SEND_FIRM_REMINDER"
  );
}

export function urgencyTone(urgency: string): Tone {
  switch (urgency) {
    case "HIGH":
      return "critical";
    case "MEDIUM":
      return "warning";
    default:
      return "neutral";
  }
}

/**
 * Plain-language copy for each reason code.
 *
 * Written for a business owner, not an engineer, and never restating a figure —
 * the amount is already on the card, and repeating it in prose is a second
 * place for it to be wrong.
 */
const REASON_LABELS: Record<string, string> = {
  INVOICE_OVERDUE: "Past its due date",
  APPROACHING_DUE_DATE: "Due shortly",
  FIRST_REMINDER: "No reminder sent yet",
  PREVIOUS_REMINDERS_IGNORED: "Earlier reminders went unanswered",
  WITHIN_NORMAL_PAYMENT_WINDOW: "Normal timing for this customer",
  CUSTOMER_PAYMENT_PATTERN_EXCEEDED: "Later than this customer usually pays",
  HIGH_VALUE_RELATIONSHIP: "One of your most valuable customers",
  PARTIAL_PAYMENT_RECEIVED: "Partly paid",
  PROMISE_BROKEN: "A promised payment date passed",
  ACTIVE_DISPUTE: "This invoice is disputed",
  ACTIVE_PROMISE: "Payment was promised for a future date",
  COLLECTION_PAUSED: "Chasing is paused",
  NO_DUE_DATE_ON_RECORD: "No due date on record",
  NO_PAYMENT_HISTORY: "Not enough history with this customer yet",
  INVOICE_SETTLED: "Nothing outstanding",
  BUDGET_EXHAUSTED: "AI analysis budget used up this month",
  ANALYSIS_UNAVAILABLE: "AI analysis was unavailable",
};

export function reasonLabel(code: string): string {
  return REASON_LABELS[code] ?? humanise(code);
}

/**
 * A reason code that describes an *absence* is neutral, never a warning.
 *
 * "No due date on record" is a fact about our data, not a judgement about the
 * customer, and colouring it like lateness would misrepresent both.
 */
export function reasonTone(code: string): Tone {
  switch (code) {
    case "INVOICE_OVERDUE":
    case "PROMISE_BROKEN":
    case "PREVIOUS_REMINDERS_IGNORED":
      return "critical";
    case "CUSTOMER_PAYMENT_PATTERN_EXCEEDED":
    case "APPROACHING_DUE_DATE":
    case "ACTIVE_DISPUTE":
      return "warning";
    case "WITHIN_NORMAL_PAYMENT_WINDOW":
    case "HIGH_VALUE_RELATIONSHIP":
      return "positive";
    default:
      return "neutral";
  }
}

/** How the draft in front of the user was actually produced. */
export type DraftProvenance = {
  label: string;
  detail: string;
  tone: Tone;
};

export function draftProvenance(
  guardOutcome: string,
  violations: readonly string[],
): DraftProvenance {
  switch (guardOutcome) {
    case "PASSED":
      return {
        label: "AI draft",
        detail: "Written by Chase's AI and checked against your invoice data.",
        tone: "neutral",
      };
    case "REGENERATED":
      return {
        label: "AI draft, rewritten",
        detail:
          "The first draft failed an automatic check, so Chase asked for another one.",
        tone: "warning",
      };
    case "TEMPLATE_FALLBACK":
      return {
        label: "Standard template",
        detail:
          violations.length > 0
            ? `The AI draft was rejected (${violations.length} check${
                violations.length === 1 ? "" : "s"
              } failed), so this is Chase's standard wording.`
            : "This is Chase's standard wording, built from your invoice data.",
        tone: "warning",
      };
    default:
      return {
        label: "No message",
        detail: "This action does not send anything to your customer.",
        tone: "neutral",
      };
  }
}

/**
 * How a recommendation was arrived at.
 *
 * `POLICY_ONLY` is stated plainly rather than hidden: the user is entitled to
 * know when no model was involved in a decision they are being asked to approve.
 */
export function sourceLabel(source: string): string {
  return source === "LLM" ? "AI analysis" : "Rules only";
}

export function sourceDetail(source: string, reasonCodes: readonly string[]): string {
  if (source === "LLM") return "Chase's AI chose from the actions your rules allow.";
  if (reasonCodes.includes("BUDGET_EXHAUSTED")) {
    return "This month's AI budget is used up, so Chase's rules decided on their own.";
  }
  if (reasonCodes.includes("ANALYSIS_UNAVAILABLE")) {
    return "AI analysis was unavailable, so Chase's rules decided on their own.";
  }
  return "Your rules left only one sensible option, so no AI analysis was needed.";
}

/** Confidence as a percentage, or nothing at all when the rules decided. */
export function confidenceLabel(source: string, confidence: number): string | null {
  if (source !== "LLM") return null;
  return `${Math.round(confidence * 100)}% confidence`;
}

/**
 * "58 days overdue", or words when there is no due date.
 *
 * `null` means no due date on record — which is not "0 days overdue", and must
 * never render as one.
 */
export function overdueLabel(daysOverdue: number | null | undefined): string {
  if (daysOverdue === null || daysOverdue === undefined) return "No due date on record";
  if (daysOverdue === 0) return "Due today";
  return `${daysOverdue} ${daysOverdue === 1 ? "day" : "days"} overdue`;
}

function humanise(code: string): string {
  const lower = code.toLowerCase().replaceAll("_", " ");
  return lower.charAt(0).toUpperCase() + lower.slice(1);
}
