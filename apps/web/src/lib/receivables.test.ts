/**
 * The client half of the Phase 3 contract.
 *
 * These are the properties that would fail silently in a component test: money
 * losing precision on the way through a float, and an unknown metric being
 * rendered as something that reads like zero.
 */
import { describe, expect, it } from "vitest";

import {
  AGING_ORDER,
  GLOSSARY,
  compareAmounts,
  customerSince,
  delayInWords,
  formatDate,
  formatMoney,
  isZero,
  labelForBucket,
  labelForState,
  lateness,
  metricUnavailable,
  openFor,
  primaryCurrency,
  reliabilityBand,
  syncProgressLabel,
  toneFor,
} from "./receivables";

describe("formatMoney", () => {
  it("formats a decimal string in its own currency", () => {
    expect(formatMoney("1234.5600", "USD", "en-US")).toBe("$1,234.56");
    expect(formatMoney("0.0000", "USD", "en-US")).toBe("$0.00");
  });

  it("never renders a different currency's symbol", () => {
    const eur = formatMoney("1000.00", "EUR", "en-US");
    expect(eur).not.toContain("$");
    expect(eur).toContain("1,000.00");
  });

  it("survives an unknown currency code rather than blanking the figure", () => {
    expect(formatMoney("50.00", "XYZ", "en-US")).toContain("50.00");
  });

  it("shows the server's value rather than NaN when the amount is unparseable", () => {
    expect(formatMoney("not-a-number", "USD", "en-US")).toBe("not-a-number USD");
  });
});

describe("compareAmounts", () => {
  it("compares without going through a float", () => {
    // 0.1 + 0.2 !== 0.3 in binary floating point; these must still order right.
    expect(compareAmounts("0.3000", "0.1000")).toBe(1);
    expect(compareAmounts("0.1000", "0.3000")).toBe(-1);
    expect(compareAmounts("0.3000", "0.3000")).toBe(0);
  });

  it("orders amounts beyond the safe-integer range correctly", () => {
    // Larger than Number.MAX_SAFE_INTEGER once scaled to minor units.
    expect(compareAmounts("90071992547409.9200", "90071992547409.9100")).toBe(1);
  });
});

describe("isZero", () => {
  it("recognises the zero the API sends", () => {
    expect(isZero("0")).toBe(true);
    expect(isZero("0.0000")).toBe(true);
    expect(isZero("0.01")).toBe(false);
  });
});

describe("lateness", () => {
  it("distinguishes no due date from due today", () => {
    // The distinction the whole null contract exists to protect.
    expect(lateness(null)).toBe("No due date on record");
    expect(lateness(0)).toBe("Due today");
    expect(lateness(null)).not.toContain("0");
  });

  it("reads naturally on both sides of the due date", () => {
    expect(lateness(1)).toBe("1 day overdue");
    expect(lateness(57)).toBe("57 days overdue");
    expect(lateness(-1)).toBe("Due tomorrow");
    expect(lateness(-9)).toBe("Due in 9 days");
  });
});

describe("collection state presentation", () => {
  it("maps state to a tone", () => {
    expect(toneFor("overdue")).toBe("critical");
    expect(toneFor("due_soon")).toBe("warning");
    expect(toneFor("paid")).toBe("positive");
    expect(toneFor("no_due_date")).toBe("neutral");
  });

  it("labels every state the API can return", () => {
    for (const state of [
      "overdue",
      "due_soon",
      "open",
      "paid",
      "no_due_date",
      "closed",
    ] as const) {
      expect(labelForState(state)).toBeTruthy();
    }
  });
});

describe("aging buckets", () => {
  it("lists no_due_date last and separately", () => {
    expect(AGING_ORDER[AGING_ORDER.length - 1]).toBe("no_due_date");
    expect(AGING_ORDER).toContain("1_30");
  });

  it("labels the no-due-date bucket as its own thing, not as an age", () => {
    expect(labelForBucket("no_due_date")).toBe("No due date");
    expect(labelForBucket("1_30")).toBe("1–30 days");
  });
});

describe("metricUnavailable", () => {
  it("says what is missing and never implies zero", () => {
    const message = metricUnavailable(1);
    expect(message).toContain("Not enough payment history");
    expect(message).toContain("2 more paid invoices");
    expect(message).not.toContain("0 days");
    expect(message).not.toBe("—");
  });

  it("uses the singular when one invoice is missing", () => {
    expect(metricUnavailable(2)).toContain("1 more paid invoice");
  });

  it("does not go negative once the threshold is met", () => {
    expect(metricUnavailable(9)).toBe("Not enough payment history yet");
  });
});

describe("reliabilityBand", () => {
  it("reports an unknown score as unknown, never as worst", () => {
    expect(reliabilityBand(null)).toEqual({ label: "Unknown", tone: "neutral" });
    expect(reliabilityBand(0)).toEqual({ label: "Unreliable", tone: "critical" });
  });

  it("bands a known score", () => {
    expect(reliabilityBand(92).tone).toBe("positive");
    expect(reliabilityBand(70).tone).toBe("warning");
  });
});

describe("delayInWords", () => {
  it("keeps the sign, so early payers read as early", () => {
    expect(delayInWords("6.00")).toBe("Pays 6 days late on average");
    expect(delayInWords("-8.00")).toBe("Pays 8 days early on average");
    expect(delayInWords("0.00")).toBe("Pays on the due date");
  });

  it("returns null for an unknown average rather than inventing a phrase", () => {
    expect(delayInWords(null)).toBeNull();
  });
});

describe("primaryCurrency", () => {
  it("headlines the organization's own currency when present", () => {
    const rows = [{ currency: "EUR" }, { currency: "USD" }];
    expect(primaryCurrency(rows, "USD")).toEqual({ currency: "USD" });
  });

  it("falls back to the first row rather than inventing a total", () => {
    const rows = [{ currency: "EUR" }];
    expect(primaryCurrency(rows, "USD")).toEqual({ currency: "EUR" });
  });

  it("returns null on an empty ledger", () => {
    expect(primaryCurrency([], "USD")).toBeNull();
  });
});

// --- Phase 3.5 -------------------------------------------------------------

describe("formatDate", () => {
  it("renders a date plainly", () => {
    expect(formatDate("2026-06-15")).toContain("2026");
  });

  it("says nothing rather than inventing a date", () => {
    expect(formatDate(null)).toBe("—");
    expect(formatDate(null, "not on record")).toBe("not on record");
    expect(formatDate("not-a-date")).toBe("—");
  });
});

describe("openFor", () => {
  it("reports how long an invoice has been open, distinct from lateness", () => {
    const now = new Date("2026-06-30T00:00:00Z");
    expect(openFor("2026-06-30", now)).toBe("Issued today");
    expect(openFor("2026-06-29", now)).toBe("Open 1 day");
    expect(openFor("2026-06-01", now)).toBe("Open 29 days");
    expect(openFor("2026-01-01", now)).toContain("months");
  });

  it("returns null rather than a guess when there is no issue date", () => {
    expect(openFor(null)).toBeNull();
    expect(openFor("nonsense")).toBeNull();
  });
});

describe("customerSince", () => {
  it("prefers the provider's own creation date", () => {
    expect(customerSince("2020-01-01T00:00:00Z", "2024-05-05")).toEqual({
      date: "2020-01-01T00:00:00Z",
      basis: "provider",
    });
  });

  it("falls back to the first invoice and says so", () => {
    // The two are different claims; the caller must be able to label it.
    expect(customerSince(null, "2024-05-05")).toEqual({
      date: "2024-05-05",
      basis: "first-invoice",
    });
  });

  it("returns null when neither exists rather than inventing one", () => {
    expect(customerSince(null, null)).toBeNull();
  });
});

describe("syncProgressLabel", () => {
  it("reports every state a job can be in", () => {
    expect(syncProgressLabel("QUEUED", 0)).toContain("queued");
    expect(syncProgressLabel("RUNNING", 0)).toBe("Importing…");
    expect(syncProgressLabel("RUNNING", 76)).toContain("76 records so far");
    expect(syncProgressLabel("SUCCEEDED", 76)).toContain("complete");
    expect(syncProgressLabel("PARTIAL", 20)).toContain("partly");
    expect(syncProgressLabel("FAILED", 0)).toContain("failed");
  });

  it("says nothing when there is no job", () => {
    expect(syncProgressLabel(null, 0)).toBe("");
    expect(syncProgressLabel(undefined, 0)).toBe("");
  });
});

describe("GLOSSARY", () => {
  it("defines every dashboard concept in plain language", () => {
    for (const key of ["outstanding", "open", "overdue", "dueSoon", "aging"] as const) {
      expect(GLOSSARY[key].length).toBeGreaterThan(10);
    }
    expect(GLOSSARY.overdue).toContain("due date has passed");
  });
});
