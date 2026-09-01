import { describe, expect, it } from "vitest";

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
} from "./recommendations";

describe("actionLabel", () => {
  it("reads as an instruction to a business owner", () => {
    expect(actionLabel("SEND_FRIENDLY_REMINDER")).toBe("Send a friendly reminder");
    expect(actionLabel("REQUEST_OWNER_REVIEW")).toBe("Needs your review");
  });

  it("degrades to readable words for a code it has never seen", () => {
    // A Phase 5 action must not render as raw SCREAMING_SNAKE in the UI.
    expect(actionLabel("SOME_FUTURE_ACTION")).toBe("Some future action");
  });
});

describe("isSendingAction", () => {
  it("is true only for the three that put a message in front of a customer", () => {
    expect(isSendingAction("SEND_FRIENDLY_REMINDER")).toBe(true);
    expect(isSendingAction("SEND_PROFESSIONAL_REMINDER")).toBe(true);
    expect(isSendingAction("SEND_FIRM_REMINDER")).toBe(true);
    expect(isSendingAction("NO_ACTION")).toBe(false);
    expect(isSendingAction("FLAG_DISPUTE")).toBe(false);
    expect(isSendingAction("REQUEST_OWNER_REVIEW")).toBe(false);
  });
});

describe("reason codes", () => {
  it("describes an absence as an absence, not as a judgement", () => {
    expect(reasonLabel("NO_PAYMENT_HISTORY")).toBe(
      "Not enough history with this customer yet",
    );
    expect(reasonLabel("NO_DUE_DATE_ON_RECORD")).toBe("No due date on record");
  });

  it("colours an absence neutrally rather than as a warning", () => {
    // "We do not know" is a fact about our data, not a fact about the customer.
    expect(reasonTone("NO_DUE_DATE_ON_RECORD")).toBe("neutral");
    expect(reasonTone("NO_PAYMENT_HISTORY")).toBe("neutral");
  });

  it("colours lateness critically and normal timing positively", () => {
    expect(reasonTone("INVOICE_OVERDUE")).toBe("critical");
    expect(reasonTone("PROMISE_BROKEN")).toBe("critical");
    expect(reasonTone("WITHIN_NORMAL_PAYMENT_WINDOW")).toBe("positive");
  });

  it("never restates a figure in prose", () => {
    // The amount is already on the card; a second copy is a second place to be
    // wrong, and the API deliberately sends codes rather than sentences.
    for (const code of Object.keys({
      INVOICE_OVERDUE: 1,
      PARTIAL_PAYMENT_RECEIVED: 1,
      HIGH_VALUE_RELATIONSHIP: 1,
    })) {
      expect(reasonLabel(code)).not.toMatch(/\d/);
    }
  });
});

describe("draftProvenance", () => {
  it("distinguishes a model draft from the standard template", () => {
    expect(draftProvenance("PASSED", []).label).toBe("AI draft");
    expect(draftProvenance("TEMPLATE_FALLBACK", []).label).toBe("Standard template");
  });

  it("says why the user is looking at a template", () => {
    const provenance = draftProvenance("TEMPLATE_FALLBACK", ["unverified_amount:$9,999.00"]);
    expect(provenance.detail).toContain("rejected");
    expect(provenance.detail).toContain("1 check failed");
  });

  it("pluralises the failed-check count", () => {
    const provenance = draftProvenance("TEMPLATE_FALLBACK", ["a", "b"]);
    expect(provenance.detail).toContain("2 checks failed");
  });

  it("says a non-sending action sends nothing", () => {
    expect(draftProvenance("NOT_APPLICABLE", []).detail).toContain("does not send");
  });
});

describe("source", () => {
  it("states plainly when no model was involved", () => {
    expect(sourceLabel("POLICY_ONLY")).toBe("Rules only");
    expect(sourceLabel("LLM")).toBe("AI analysis");
  });

  it("explains a budget exhaustion rather than looking like a normal answer", () => {
    expect(sourceDetail("POLICY_ONLY", ["BUDGET_EXHAUSTED"])).toContain("budget is used up");
  });

  it("explains an outage rather than looking like a normal answer", () => {
    expect(sourceDetail("POLICY_ONLY", ["ANALYSIS_UNAVAILABLE"])).toContain("unavailable");
  });

  it("explains a short-circuit as the rules being decisive", () => {
    expect(sourceDetail("POLICY_ONLY", ["INVOICE_SETTLED"])).toContain("only one sensible option");
  });

  it("shows confidence only when a model produced it", () => {
    expect(confidenceLabel("LLM", 0.82)).toBe("82% confidence");
    // A deterministic answer has no confidence to report; showing "100%" would
    // dress a rule up as a judgement.
    expect(confidenceLabel("POLICY_ONLY", 1)).toBeNull();
  });
});

describe("overdueLabel", () => {
  it("distinguishes no due date from due today", () => {
    // The backend keeps `null` and `0` distinct the whole way here precisely so
    // this line can be true.
    expect(overdueLabel(null)).toBe("No due date on record");
    expect(overdueLabel(undefined)).toBe("No due date on record");
    expect(overdueLabel(0)).toBe("Due today");
  });

  it("pluralises days", () => {
    expect(overdueLabel(1)).toBe("1 day overdue");
    expect(overdueLabel(58)).toBe("58 days overdue");
  });
});

describe("urgencyTone", () => {
  it("maps urgency onto the shared semantic tones", () => {
    expect(urgencyTone("HIGH")).toBe("critical");
    expect(urgencyTone("MEDIUM")).toBe("warning");
    expect(urgencyTone("LOW")).toBe("neutral");
  });
});
