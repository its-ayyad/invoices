"""``ReceivablesService`` -- derived facts the database does not store.

Two things live here and nowhere else.

**Today, in the organization's timezone.** Overdue-ness is a calendar question
answered in the business's own timezone, not the database server's. It is
resolved **once per request** and threaded through every query, so two invoices
in one response are always evaluated against the same date -- a request that
straddled midnight while computing per-row dates could report an invoice as both
overdue and not.

**The presentation-neutral derivation of lateness.** ``days_overdue`` and
``collection_state`` are computed here rather than in the client, so the web app
and any later client cannot drift into disagreeing about which invoices are late.
Both travel as data; no prose is assembled server-side.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from chase.core.clock import utc_now
from chase.core.logging import get_logger
from chase.models.enums import InvoiceStatus

if TYPE_CHECKING:
    from chase.models.invoice import Invoice

log = get_logger(__name__)

CollectionState = Literal["overdue", "due_soon", "open", "paid", "no_due_date", "closed"]

#: How long a newly discovered customer is badged "New".
#:
#: Evaluated **at read time** against `first_seen_at`, so the badge expires on
#: its own. Nothing sweeps the table, no job flips a flag, and there is no
#: window in which the database disagrees with the screen -- a stored
#: `is_new` boolean would be wrong for up to a whole job interval every night.
NEW_CUSTOMER_WINDOW = timedelta(hours=24)


def is_newly_seen(first_seen_at: datetime | None, now: datetime) -> bool:
    """Whether a customer counts as newly discovered by Chase.

    ``first_seen_at`` is ``None`` for every customer that arrived in the initial
    full import -- the baseline. Those are never New: they were already in the
    business's ledger before Chase could observe an arrival, and badging a whole
    imported book "New" would say nothing.

    It is also ``None`` for customers synced before this field existed, which
    degrades the same safe way.
    """
    if first_seen_at is None:
        return False
    return now - first_seen_at < NEW_CUSTOMER_WINDOW


def today_in(timezone_name: str) -> date:
    """The organization's current calendar date.

    Falls back to UTC on an unknown zone rather than raising: a malformed
    timezone should degrade the accuracy of a date by hours, not take the
    dashboard down. The fallback is logged because it is a data problem someone
    should fix.
    """
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("receivables.unknown_timezone", timezone=timezone_name)
        return utc_now().date()
    return utc_now().astimezone(zone).date()


def days_overdue(invoice: Invoice, today: date) -> int | None:
    """Whole days past due, or ``None`` when there is no due date.

    **Never 0 for a missing due date.** `null` means "no due date on record";
    `0` means "due today". They are different facts and the API keeps them
    distinguishable (AI.md 2.1, policy rule P5a).
    """
    if invoice.due_date is None:
        return None
    return (today - invoice.due_date).days


def collection_state(invoice: Invoice, today: date, due_soon_days: int) -> CollectionState:
    """How this invoice reads to a collector, derived not stored.

    Order matters: an invoice is overdue before it is merely open, and a paid or
    void invoice is neither regardless of its dates.
    """
    if invoice.status is InvoiceStatus.PAID:
        return "paid"
    if invoice.status in (InvoiceStatus.VOID, InvoiceStatus.DRAFT) or invoice.balance <= 0:
        return "closed"
    if invoice.due_date is None:
        return "no_due_date"
    overdue_by = (today - invoice.due_date).days
    if overdue_by > 0:
        return "overdue"
    if -overdue_by <= due_soon_days:
        return "due_soon"
    return "open"


@dataclass(frozen=True, slots=True)
class AttentionReason:
    """Why an invoice is on the shortlist, as data rather than a sentence.

    The client composes the wording. Assembling it here would freeze the
    phrasing into the API and put presentation in the wrong layer.
    """

    days_overdue: int | None
    balance: Decimal
    currency: str


class ReceivablesService:
    """Thin: it owns the timezone and the derivations, not the SQL."""

    def __init__(self, *, timezone_name: str, currency: str, due_soon_days: int) -> None:
        self._timezone_name = timezone_name
        self._currency = currency
        self._due_soon_days = due_soon_days
        self._today = today_in(timezone_name)

    @property
    def organization_currency(self) -> str:
        """The currency the organization reports in.

        Used to pick the primary figure when a ledger holds several
        currencies -- never to convert between them, which would require an
        exchange rate we have no source or policy for.
        """
        return self._currency

    @property
    def today(self) -> date:
        return self._today

    @property
    def due_soon_days(self) -> int:
        return self._due_soon_days

    def days_overdue(self, invoice: Invoice) -> int | None:
        return days_overdue(invoice, self._today)

    def collection_state(self, invoice: Invoice) -> CollectionState:
        return collection_state(invoice, self._today, self._due_soon_days)

    def amount_paid(self, invoice: Invoice) -> Decimal:
        """Sum of this invoice's allocations. **Display only.**

        Never the source of ``balance`` -- the provider is the sole authority on
        that (invariant I1). Where the two disagree (a credit note, a write-off,
        a provider adjustment) ``balance`` is right and this is merely the sum of
        payments we happen to know about.
        """
        return sum(
            (p.amount for p in invoice.payments if p.deleted_at is None),
            start=Decimal(0),
        )

    def reason_for(self, invoice: Invoice) -> AttentionReason:
        return AttentionReason(
            days_overdue=self.days_overdue(invoice),
            balance=invoice.balance,
            currency=invoice.currency,
        )


__all__ = [
    "AttentionReason",
    "CollectionState",
    "ReceivablesService",
    "collection_state",
    "days_overdue",
    "today_in",
    "uuid",
]
