"""``FactBuilder`` -- assembling ``CollectionFacts`` from the database, and only from it.

Every field it produces comes from SQL plus arithmetic. Nothing here is ever
supplied, adjusted, or confirmed by a model: this is the input side of the
boundary that the whole phase rests on.

**The rule that shapes this file: no ``None`` -> 0 coercion.** A fact that is
unknown stays ``None`` all the way through. An invoice with no due date has
``days_overdue = None``, never ``0`` -- because ``0`` means *due today*, which is
a different and specific claim. A customer below the three-invoice threshold has
``average_payment_delay_days = None``, never the average of one invoice.
Downstream, rules that depend on an unknown fact are **skipped**, and skipping is
not passing.

**Today is the organization's today.** Overdue-ness is a calendar question
answered in the business's own timezone, exactly as ``ReceivablesService``
answers it -- the two must never disagree about whether an invoice is late.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from chase.core.clock import date_in, utc_now
from chase.core.logging import get_logger
from chase.models.customer import Customer
from chase.models.invoice import Invoice
from chase.models.organization import Organization
from chase.policy.facts import CollectionFacts

log = get_logger(__name__)

#: The decile that makes a relationship "high value" (AI.md P13). ``None`` when
#: the organization has too few customers for a decile to mean anything --
#: skipped, not assumed.
HIGH_VALUE_PERCENTILE = Decimal("0.90")
MIN_CUSTOMERS_FOR_DECILE = 10


class FactBuilder:
    """Reads. Never writes, and never calls a provider or a model."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def build(self, organization_id: uuid.UUID, invoice_id: uuid.UUID) -> CollectionFacts | None:
        """One invoice's complete decision input, or ``None`` if it is gone.

        ``organization_id`` is the first positional argument on purpose: it is
        layer 1 of tenant isolation, checked by ``tools/lint_org_scope.py`` and
        backed by row-level security underneath.
        """
        row = self._session.execute(
            select(Invoice, Customer, Organization)
            .join(Customer, Customer.id == Invoice.customer_id)
            .join(Organization, Organization.id == Invoice.organization_id)
            .where(
                Invoice.organization_id == organization_id,
                Invoice.id == invoice_id,
                Invoice.deleted_at.is_(None),
            )
        ).one_or_none()
        if row is None:
            return None

        invoice, customer, organization = row
        # One instant, read once. `facts.today` is derived from it, so the two
        # can never disagree and the whole decision is reproducible from it.
        as_of = utc_now()
        today = date_in(as_of, organization.timezone)

        return CollectionFacts(
            organization_id=organization_id,
            invoice_id=invoice.id,
            customer_id=customer.id,
            # -- invoice: the provider is truth for every one of these --------
            invoice_number=invoice.invoice_number,
            amount=invoice.amount,
            balance=invoice.balance,
            currency=invoice.currency or organization.currency,
            issue_date=invoice.issue_date,
            due_date=invoice.due_date,
            status=invoice.status,
            days_overdue=_days_overdue(invoice.due_date, today),
            days_since_issue=_days_between(invoice.issue_date, today),
            days_until_due=_days_until(invoice.due_date, today),
            is_partially_paid=invoice.amount > invoice.balance > 0,
            payment_link=None,
            collection_paused_until=None,
            # -- customer: NULL below the threshold, all three together -------
            customer_name=customer.company_name or customer.name,
            customer_invoice_count=customer.invoice_count,
            customer_paid_count=customer.paid_invoice_count,
            average_payment_delay_days=customer.average_payment_delay_days,
            payment_delay_stddev_days=customer.payment_delay_stddev_days,
            payment_reliability_score=customer.payment_reliability_score,
            relationship_value=customer.relationship_value,
            is_high_value_relationship=self._is_high_value(organization_id, customer),
            invoice_value_vs_customer_average=_value_ratio(invoice, customer),
            last_payment_at=customer.last_payment_at,
            days_since_last_payment=_days_between(
                customer.last_payment_at.date() if customer.last_payment_at else None, today
            ),
            # -- communication history ----------------------------------------
            #
            # Structurally 0 in Phase 4: no message has been sent, so none can
            # have been ignored. Arithmetically correct, not a placeholder --
            # and it is what makes P9 the operative reminder rule. Phase 5
            # replaces this with a count over `messages`; it must never be
            # "corrected" to None, which would suppress every reminder.
            previous_reminder_count=0,
            days_since_last_reminder=None,
            # -- dispute / promise: Phase 5 tables. Constant, and P2/P3 exist --
            active_dispute=False,
            active_promise_date=None,
            broken_promise_count=0,
            # -- organization policy ------------------------------------------
            org_timezone=organization.timezone,
            org_default_tone=organization.default_tone.value,
            org_currency=organization.currency,
            min_days_between_reminders=organization.min_days_between_reminders,
            quiet_hours=_quiet_hours(organization),
            as_of=as_of,
            business_name=organization.name,
        )

    # -- derived relationship standing --------------------------------------

    def _is_high_value(self, organization_id: uuid.UUID, customer: Customer) -> bool | None:
        """Top decile by relationship value, or ``None`` when undecidable.

        Below ten customers a decile is not a statistic, it is an accident of a
        small sample. Returning ``None`` means P13 is *skipped*, which is the
        honest answer -- returning ``False`` would assert this customer is not
        important, on no evidence.
        """
        if customer.relationship_value is None:
            return None

        values = (
            self._session.execute(
                select(Customer.relationship_value).where(
                    Customer.organization_id == organization_id,
                    Customer.deleted_at.is_(None),
                    Customer.relationship_value.is_not(None),
                )
            )
            .scalars()
            .all()
        )

        if len(values) < MIN_CUSTOMERS_FOR_DECILE:
            return None

        ordered = sorted(Decimal(str(value)) for value in values)
        index = int(len(ordered) * HIGH_VALUE_PERCENTILE)
        threshold = ordered[min(index, len(ordered) - 1)]
        return customer.relationship_value >= threshold


# ---------------------------------------------------------------------------
# Derivations. Each one preserves `None` rather than substituting a number.
# ---------------------------------------------------------------------------


def _days_overdue(due_date: date | None, today: date) -> int | None:
    """``None`` when there is no due date -- **never 0**.

    ``null`` means "no due date on record" and ``0`` means "due today". They are
    different facts, they lead to different actions, and the entire reason P5a
    exists is that collapsing them produces a reminder about a deadline the
    business never set.
    """
    if due_date is None:
        return None
    delta = (today - due_date).days
    return delta if delta > 0 else 0


def _days_until(due_date: date | None, today: date) -> int | None:
    if due_date is None:
        return None
    delta = (due_date - today).days
    return delta if delta >= 0 else None


def _days_between(earlier: date | None, today: date) -> int | None:
    return None if earlier is None else (today - earlier).days


def _value_ratio(invoice: Invoice, customer: Customer) -> float | None:
    """This invoice against the customer's average. ``None`` with no history."""
    if not customer.invoice_count or customer.total_invoiced <= 0:
        return None
    average = customer.total_invoiced / customer.invoice_count
    if average <= 0:
        return None
    return float(invoice.amount / average)


def _quiet_hours(organization: Organization) -> tuple[str, str] | None:
    """Both ends or neither -- half a window is not a window."""
    start, end = organization.quiet_hours_start, organization.quiet_hours_end
    if start is None or end is None:
        return None
    return (start.strftime("%H:%M"), end.strftime("%H:%M"))
