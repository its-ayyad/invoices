"""``CollectionFacts`` -- the complete, deterministic input to a decision.

**Every field here is computed from the database. None is ever supplied by a
model.** This is the whole input surface the policy engine and the model get
about an invoice, and building it is pure SQL plus arithmetic.

Two rules govern the shape:

**No ``None`` -> 0 coercion, anywhere.** A nullable field is ``None`` when the
fact is *unknown*, and rules that depend on an unknown fact are **skipped**,
never evaluated against a substituted value. A missing due date is not "due
today"; an unknown payment history is not "pays on time". The distinction is
load-bearing for policy rules P5a and P8b (AI.md 2.1).

**Absent facts stay absent in the prompt too.** ``for_model()`` renders unknowns
as JSON ``null`` and the system prompt states that ``null`` means *not known*.
The message prompt goes further and omits the slot entirely -- a field the model
never sees is one it cannot transcribe wrongly.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from chase.core.clock import date_in
from chase.models.enums import InvoiceStatus


@dataclass(frozen=True, slots=True)
class CollectionFacts:
    """One invoice, its customer, and the org policy that governs it."""

    # -- identity (never sent to a model) ----------------------------------
    organization_id: uuid.UUID
    invoice_id: uuid.UUID
    customer_id: uuid.UUID

    # -- invoice: provider-owned, never model-owned ------------------------
    invoice_number: str | None
    amount: Decimal
    balance: Decimal
    currency: str
    issue_date: date | None
    #: Nullable. QuickBooks permits an invoice with no due date.
    due_date: date | None
    status: InvoiceStatus
    #: ``None`` when ``due_date`` is ``None`` -- **never 0**. `null` means "no
    #: due date on record"; `0` means "due today", and they are different facts.
    days_overdue: int | None
    days_since_issue: int | None
    days_until_due: int | None
    is_partially_paid: bool
    payment_link: str | None
    collection_paused_until: datetime | None

    # -- customer relationship ---------------------------------------------
    customer_name: str
    customer_invoice_count: int
    customer_paid_count: int
    #: All three are ``None`` together below 3 completed invoices. A score
    #: beside a delay silently computed from one invoice would be the same
    #: fabrication wearing a different hat.
    average_payment_delay_days: Decimal | None
    payment_delay_stddev_days: Decimal | None
    payment_reliability_score: int | None
    relationship_value: Decimal | None
    #: ``None`` when the org has fewer customers than the decile needs, in
    #: which case P13 is skipped rather than assumed.
    is_high_value_relationship: bool | None
    invoice_value_vs_customer_average: float | None
    last_payment_at: datetime | None
    days_since_last_payment: int | None

    # -- communication history ---------------------------------------------
    #: **Structurally 0 in Phase 4.** No message has been sent, so none can have
    #: been ignored. Arithmetically correct, not a placeholder -- and it makes
    #: P9 the operative reminder rule. Must not later be "corrected" to None.
    previous_reminder_count: int
    days_since_last_reminder: int | None

    # -- dispute / promise state (Phase 5 supplies these) ------------------
    active_dispute: bool
    active_promise_date: date | None
    broken_promise_count: int

    # -- organization policy -----------------------------------------------
    org_timezone: str
    org_default_tone: str
    org_currency: str
    min_days_between_reminders: int
    quiet_hours: tuple[str, str] | None

    #: **The single logical clock for this decision.** Every time-dependent
    #: calculation downstream -- the send-time clamp, the horizon, the
    #: quiet-hours shift -- measures from this instant, not from whenever the
    #: code happens to run.
    #:
    #: Without it those calculations read the wall clock independently of the
    #: facts, which agree in production and diverge the moment anything is
    #: replayed or verified against a fixed fixture. That divergence produced a
    #: spurious `send_at_in_past` correction during live verification: the model
    #: answered correctly relative to the facts it was given, and the validator
    #: judged it against a different "now".
    #:
    #: Provenance timestamps are deliberately NOT this: `resolved_at`, audit
    #: rows, and the usage ledger's billing period record when a write really
    #: happened and stay on the wall clock. Decision arithmetic uses `as_of`;
    #: history uses the real clock.
    as_of: datetime

    # -- provenance ---------------------------------------------------------
    business_name: str

    @property
    def today(self) -> date:
        """The organization's calendar date **at ``as_of``**.

        Derived rather than stored: a stored copy could be set to a date that
        contradicts the instant beside it, and every overdue calculation in the
        product would then depend on which of the two a caller happened to read.
        """
        return date_in(self.as_of, self.org_timezone)

    @property
    def is_collectable(self) -> bool:
        """Open, undeleted, and with money still owed."""
        return (
            self.status in (InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID) and self.balance > 0
        )

    @property
    def is_overdue(self) -> bool:
        """``days_overdue`` may be ``None``; that is not overdue."""
        return self.days_overdue is not None and self.days_overdue > 0

    @property
    def has_payment_history(self) -> bool:
        return self.average_payment_delay_days is not None

    # -- the model's view ---------------------------------------------------

    def for_model(self, allowed_actions: list[str]) -> dict[str, Any]:
        """The **only** thing sent to a model. Minimised by construction.

        No identifiers, no email address, no other invoice, no other customer,
        no organization name beyond the sender's own business. A model cannot
        leak what it was never given.

        Decimals render as strings so the model transcribes rather than
        computes, and so no float rounding can enter a money figure.
        """
        return {
            "invoice": {
                "invoice_number": self.invoice_number,
                "amount": _money(self.amount),
                "balance": _money(self.balance),
                "currency": self.currency,
                "issue_date": _iso(self.issue_date),
                "due_date": _iso(self.due_date),
                "days_overdue": self.days_overdue,
                "days_since_issue": self.days_since_issue,
                "days_until_due": self.days_until_due,
                "status": self.status.value,
                "is_partially_paid": self.is_partially_paid,
            },
            "customer": {
                "display_name": self.customer_name,
                "invoice_count": self.customer_invoice_count,
                "paid_invoice_count": self.customer_paid_count,
                "average_payment_delay_days": _number(self.average_payment_delay_days),
                "payment_delay_stddev_days": _number(self.payment_delay_stddev_days),
                "payment_reliability_score": self.payment_reliability_score,
                "relationship_value": _money(self.relationship_value),
                "invoice_value_vs_customer_average": self.invoice_value_vs_customer_average,
                "is_high_value_relationship": self.is_high_value_relationship,
                "days_since_last_payment": self.days_since_last_payment,
            },
            "history": {
                "previous_reminder_count": self.previous_reminder_count,
                "days_since_last_reminder": self.days_since_last_reminder,
                "active_dispute": self.active_dispute,
                "active_promise_date": _iso(self.active_promise_date),
                "broken_promise_count": self.broken_promise_count,
            },
            "policy": {
                "allowed_actions": allowed_actions,
                "org_default_tone": self.org_default_tone,
                "min_days_between_reminders": self.min_days_between_reminders,
                "quiet_hours": list(self.quiet_hours) if self.quiet_hours else None,
                "org_timezone": self.org_timezone,
                "today": _iso(self.today),
            },
        }

    def for_message(self, action: str, tone: str) -> dict[str, Any]:
        """The message generator's view -- **narrower** than ``for_model``.

        Two differences from the decision view, and both are safety rather than
        economy:

        **Unknown slots are omitted, not rendered as ``null``.** A field the
        model never sees is one it cannot transcribe wrongly. The decision
        prompt needs to reason *about* an absence, so it gets an explicit
        ``null``; a draft has nothing to say about one, so it gets nothing.

        **Money arrives pre-formatted, as a display string.** The model's job is
        to transcribe, never to compute or reformat -- and ``ContentGuard``
        checks every figure in the result against these exact values.
        """
        slots: dict[str, Any] = {
            "action": action,
            "tone": tone,
            "customer_name": self.customer_name,
            "business_name": self.business_name,
            "currency": self.currency,
            "amount": _display_money(self.amount, self.currency),
            "balance": _display_money(self.balance, self.currency),
        }
        if self.invoice_number:
            slots["invoice_number"] = self.invoice_number
        if self.issue_date is not None:
            slots["issue_date"] = _iso(self.issue_date)
        # Lateness is speakable only when a due date exists. This is P5a and the
        # guard's `lateness_without_due_date` check agreeing at the prompt layer.
        if self.due_date is not None:
            slots["due_date"] = _iso(self.due_date)
            if self.days_overdue is not None and self.days_overdue > 0:
                slots["days_overdue"] = self.days_overdue
        if self.is_partially_paid:
            slots["partially_paid"] = True
        if self.payment_link:
            slots["payment_link"] = self.payment_link
        return slots

    # -- change detection ---------------------------------------------------

    def fact_hash(self) -> str:
        """Stable hash over the **material** fields only.

        Cosmetic movement -- a phone number, ``last_synced_at``, a re-sync that
        changed nothing -- must not trigger a paid model call. Only facts that
        could change the decision are hashed.
        """
        # `as_of` and `today` are deliberately absent. They record WHEN the facts
        # were assembled, not WHAT they say -- including either would change the
        # hash on every rebuild and defeat the gate entirely, so a nightly sweep
        # would re-decide an unchanged ledger and pay for it every night.
        material = {
            "balance": _money(self.balance),
            "amount": _money(self.amount),
            "currency": self.currency,
            "status": self.status.value,
            "due_date": _iso(self.due_date),
            "days_overdue": self.days_overdue,
            "collection_paused_until": _iso(self.collection_paused_until),
            "avg_delay": _number(self.average_payment_delay_days),
            "stddev": _number(self.payment_delay_stddev_days),
            "reliability": self.payment_reliability_score,
            "high_value": self.is_high_value_relationship,
            "reminders": self.previous_reminder_count,
            "days_since_last_reminder": self.days_since_last_reminder,
            "dispute": self.active_dispute,
            "promise": _iso(self.active_promise_date),
            "broken_promises": self.broken_promise_count,
            "min_days_between_reminders": self.min_days_between_reminders,
        }
        encoded = json.dumps(material, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


#: Symbols for the currencies a small-business ledger actually carries. An
#: unknown currency renders as a bare figure rather than a guessed symbol.
_CURRENCY_SYMBOLS = {"USD": "$", "CAD": "$", "AUD": "$", "GBP": "£", "EUR": "€", "JPY": "¥"}


def _money(value: Decimal | None) -> str | None:
    """Decimals as strings. A JSON number here would be an IEEE 754 double."""
    return None if value is None else f"{value:f}"


def _display_money(value: Decimal | None, currency: str) -> str | None:
    """Money as the customer should read it, formatted once, here.

    The model transcribes this string. It never sees a raw decimal it might
    reformat, round, or do arithmetic on -- and ``ContentGuard`` compares what
    comes back against the same authoritative values.
    """
    if value is None:
        return None
    symbol = _CURRENCY_SYMBOLS.get(currency.upper(), "")
    return f"{symbol}{value:,.2f}"


def _number(value: Decimal | None) -> float | None:
    """Statistics may be floats -- they are days, not money."""
    return None if value is None else float(value)


def _iso(value: date | datetime | None) -> str | None:
    return None if value is None else value.isoformat()
