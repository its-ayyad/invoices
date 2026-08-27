"""The queries behind the customer behavioural cache.

Runs on the **synchronous** session, in a Celery worker, because it is triggered
by a completed sync rather than by a request (ARCHITECTURE 3.3).

Two rules govern everything here:

**Below three completed invoices, every behavioural statistic is NULL.** Not the
score alone -- the average and the standard deviation too. An average computed
from one invoice is a fabricated fact, and Phase 4's policy rule P8 reads
``average_payment_delay_days`` directly (AI.md 2.1). A ``NULL`` beside a delay
silently derived from a single data point would be the same fabrication wearing a
different hat.

**Delay is measured from the provider's payment date, not ours.** ``paid_at`` is
when the customer paid; ``created_at`` is when we learned of it. Using the latter
would measure our own sync latency and label it customer behaviour.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import and_, cast, func, select

from chase.core.clock import utc_now
from chase.models.customer import Customer
from chase.models.enums import InvoiceStatus
from chase.models.invoice import Invoice
from chase.models.payment import Payment

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

#: Below this many completed invoices, the average delay, its standard
#: deviation, and the reliability score are all NULL. The threshold lives here
#: and nowhere else (AI.md 2, DATA_MODEL 4.4).
MIN_COMPLETED_INVOICES_FOR_STATISTICS = 3

#: Window for `relationship_value` (AI.md 2): a customer's invoiced total over
#: the last twelve months.
RELATIONSHIP_VALUE_DAYS = 365

#: `broken_promise_count` is a term in the reliability formula whose table
#: (`promises`) arrives in Phase 4. Until then it is arithmetically zero -- no
#: promise can have been made, so none can have been broken. That is a true
#: value, not a placeholder, and it must not later be "corrected" to NULL.
BROKEN_PROMISE_COUNT_UNTIL_PHASE_4 = 0


@dataclass(frozen=True, slots=True)
class CustomerMetrics:
    """Everything the cache holds for one customer.

    The three statistics are `None` together or present together -- never a
    score without the inputs it was computed from.
    """

    customer_id: uuid.UUID
    invoice_count: int
    paid_invoice_count: int
    total_invoiced: Decimal
    total_outstanding: Decimal
    last_payment_at: datetime | None
    relationship_value: Decimal | None
    average_payment_delay_days: Decimal | None
    payment_delay_stddev_days: Decimal | None
    payment_reliability_score: int | None


class MetricsRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def customer_ids_with_activity(
        self, organization_id: uuid.UUID, *, since: datetime
    ) -> Sequence[uuid.UUID]:
        """Customers whose invoices or payments changed since a timestamp.

        Recomputing every customer after every sync would be work proportional
        to the ledger rather than to what changed.
        """
        invoices = select(Invoice.customer_id).where(
            Invoice.organization_id == organization_id,
            Invoice.updated_at >= since,
        )
        payments = select(Payment.customer_id).where(
            Payment.organization_id == organization_id,
            Payment.updated_at >= since,
        )
        statement = select(Customer.id).where(
            Customer.organization_id == organization_id,
            Customer.id.in_(invoices.union(payments).subquery().select()),
        )
        return list(self._session.execute(statement).scalars().all())

    def compute(
        self,
        organization_id: uuid.UUID,
        customer_ids: Sequence[uuid.UUID],
        *,
        today: date,
        organization_currency: str,
    ) -> list[CustomerMetrics]:
        """Recompute the cache for the named customers.

        `organization_currency` scopes the *money* columns only. They are single
        valued and cannot represent a multi-currency customer (decision D1), so
        they count invoices in the organization's own currency and the API
        discloses that with `totals_currency`. The *behavioural* statistics
        deliberately ignore currency: punctuality is a behaviour, not an amount.
        """
        if not customer_ids:
            return []

        counts = self._counts(organization_id, customer_ids, organization_currency)
        delays = self._delays(organization_id, customer_ids)
        overdue = self._overdue_counts(organization_id, customer_ids, today)
        relationship = self._relationship_values(
            organization_id, customer_ids, today, organization_currency
        )
        last_paid = self._last_payments(organization_id, customer_ids)

        metrics: list[CustomerMetrics] = []
        for customer_id in customer_ids:
            invoice_count, paid_count, invoiced, outstanding = counts.get(
                customer_id, (0, 0, Decimal(0), Decimal(0))
            )
            average, stddev, qualifying = delays.get(customer_id, (None, None, 0))

            # The threshold gates the inputs, not just the output.
            if qualifying < MIN_COMPLETED_INVOICES_FOR_STATISTICS:
                average = None
                stddev = None
                score = None
            else:
                score = reliability_score(
                    average_delay_days=average,
                    stddev_days=stddev,
                    overdue_invoice_count=overdue.get(customer_id, 0),
                )

            metrics.append(
                CustomerMetrics(
                    customer_id=customer_id,
                    invoice_count=invoice_count,
                    paid_invoice_count=paid_count,
                    total_invoiced=invoiced,
                    total_outstanding=outstanding,
                    last_payment_at=last_paid.get(customer_id),
                    relationship_value=relationship.get(customer_id),
                    average_payment_delay_days=average,
                    payment_delay_stddev_days=stddev,
                    payment_reliability_score=score,
                )
            )
        return metrics

    # -- component queries -------------------------------------------------

    def _counts(
        self,
        organization_id: uuid.UUID,
        customer_ids: Sequence[uuid.UUID],
        currency: str,
    ) -> dict[uuid.UUID, tuple[int, int, Decimal, Decimal]]:
        collectable = and_(
            Invoice.status.in_((InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID)),
            Invoice.balance > 0,
        )
        statement = (
            select(
                Invoice.customer_id,
                func.count(),
                func.count().filter(Invoice.status == InvoiceStatus.PAID),
                func.coalesce(func.sum(Invoice.amount).filter(Invoice.currency == currency), 0),
                func.coalesce(
                    func.sum(Invoice.balance).filter(
                        and_(collectable, Invoice.currency == currency)
                    ),
                    0,
                ),
            )
            .where(
                Invoice.organization_id == organization_id,
                Invoice.customer_id.in_(customer_ids),
                Invoice.deleted_at.is_(None),
            )
            .group_by(Invoice.customer_id)
        )
        return {
            row[0]: (int(row[1]), int(row[2]), row[3], row[4])
            for row in self._session.execute(statement).tuples().all()
        }

    def _delays(
        self, organization_id: uuid.UUID, customer_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[Decimal | None, Decimal | None, int]]:
        """Average and volatility of payment delay, per customer.

        An invoice is settled on the date of its **last** allocation, so
        ``max(paid_at)`` -- using the first would report a customer who took six
        months to finish paying as having paid on time.

        Excluded, each for its own reason: no due date (no deadline to be late
        against), no ``paid_at`` (unknown when they paid), and anything not yet
        ``PAID`` (a partially paid invoice has no settlement date yet, and using
        its latest instalment would systematically understate slowness).
        """
        settled = (
            select(
                Invoice.customer_id.label("customer_id"),
                Invoice.id.label("invoice_id"),
                (cast(func.max(Payment.paid_at), Invoice.due_date.type) - Invoice.due_date).label(
                    "delay"
                ),
            )
            .join(
                Payment,
                and_(
                    Payment.invoice_id == Invoice.id,
                    Payment.organization_id == organization_id,
                    Payment.deleted_at.is_(None),
                ),
            )
            .where(
                Invoice.organization_id == organization_id,
                Invoice.customer_id.in_(customer_ids),
                Invoice.deleted_at.is_(None),
                Invoice.status == InvoiceStatus.PAID,
                Invoice.due_date.is_not(None),
                Payment.paid_at.is_not(None),
            )
            .group_by(Invoice.customer_id, Invoice.id, Invoice.due_date)
            .subquery()
        )

        statement = select(
            settled.c.customer_id,
            func.avg(settled.c.delay),
            func.stddev_samp(settled.c.delay),
            func.count(),
        ).group_by(settled.c.customer_id)

        result: dict[uuid.UUID, tuple[Decimal | None, Decimal | None, int]] = {}
        for row in self._session.execute(statement).tuples().all():
            average = None if row[1] is None else Decimal(row[1]).quantize(Decimal("0.01"))
            stddev = None if row[2] is None else Decimal(row[2]).quantize(Decimal("0.01"))
            result[row[0]] = (average, stddev, int(row[3]))
        return result

    def _overdue_counts(
        self, organization_id: uuid.UUID, customer_ids: Sequence[uuid.UUID], today: date
    ) -> dict[uuid.UUID, int]:
        statement = (
            select(Invoice.customer_id, func.count())
            .where(
                Invoice.organization_id == organization_id,
                Invoice.customer_id.in_(customer_ids),
                Invoice.deleted_at.is_(None),
                Invoice.status.in_((InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID)),
                Invoice.balance > 0,
                Invoice.due_date < today,
            )
            .group_by(Invoice.customer_id)
        )
        return {row[0]: int(row[1]) for row in self._session.execute(statement).tuples().all()}

    def _relationship_values(
        self,
        organization_id: uuid.UUID,
        customer_ids: Sequence[uuid.UUID],
        today: date,
        currency: str,
    ) -> dict[uuid.UUID, Decimal]:
        """Twelve-month invoiced total. Absent -- not zero -- when dormant.

        A customer with no invoices in the window has *unknown* current value,
        which is a different statement from "worth nothing to us".
        """
        since = date.fromordinal(today.toordinal() - RELATIONSHIP_VALUE_DAYS)
        statement = (
            select(Invoice.customer_id, func.sum(Invoice.amount))
            .where(
                Invoice.organization_id == organization_id,
                Invoice.customer_id.in_(customer_ids),
                Invoice.deleted_at.is_(None),
                Invoice.currency == currency,
                Invoice.issue_date.is_not(None),
                Invoice.issue_date >= since,
            )
            .group_by(Invoice.customer_id)
        )
        return {row[0]: row[1] for row in self._session.execute(statement).tuples().all()}

    def _last_payments(
        self, organization_id: uuid.UUID, customer_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, datetime]:
        statement = (
            select(Payment.customer_id, func.max(Payment.paid_at))
            .where(
                Payment.organization_id == organization_id,
                Payment.customer_id.in_(customer_ids),
                Payment.deleted_at.is_(None),
                Payment.paid_at.is_not(None),
            )
            .group_by(Payment.customer_id)
        )
        return {
            row[0]: row[1]
            for row in self._session.execute(statement).tuples().all()
            if row[1] is not None
        }

    def apply(self, organization_id: uuid.UUID, metrics: Sequence[CustomerMetrics]) -> int:
        """Write the cache back, stamping `metrics_computed_at` on every row.

        Staleness must be visible rather than inferred, so the timestamp is
        written whether or not any value changed.
        """
        if not metrics:
            return 0

        by_id = {m.customer_id: m for m in metrics}
        rows = (
            self._session.execute(
                select(Customer).where(
                    Customer.organization_id == organization_id,
                    Customer.id.in_(list(by_id)),
                )
            )
            .scalars()
            .all()
        )

        now = utc_now()
        for customer in rows:
            m = by_id[customer.id]
            customer.invoice_count = m.invoice_count
            customer.paid_invoice_count = m.paid_invoice_count
            customer.total_invoiced = m.total_invoiced
            customer.total_outstanding = m.total_outstanding
            customer.last_payment_at = m.last_payment_at
            customer.relationship_value = m.relationship_value
            customer.average_payment_delay_days = m.average_payment_delay_days
            customer.payment_delay_stddev_days = m.payment_delay_stddev_days
            customer.payment_reliability_score = m.payment_reliability_score
            customer.metrics_computed_at = now

        self._session.commit()
        return len(rows)


def reliability_score(
    *,
    average_delay_days: Decimal | None,
    stddev_days: Decimal | None,
    overdue_invoice_count: int,
    broken_promise_count: int = BROKEN_PROMISE_COUNT_UNTIL_PHASE_4,
) -> int | None:
    """The transparent 0-100 formula from AI.md 2, implemented verbatim.

    Deterministic and explainable on purpose: a score that drives money
    conversations has to be defensible to the person it describes.

    Returns ``None`` when the inputs are unknown -- callers gate on the
    three-invoice threshold before reaching here, and this second check makes
    the function safe to call directly.
    """
    if average_delay_days is None or stddev_days is None:
        return None

    punctuality = _clamp(average_delay_days, 0, 60) * Decimal("1.0")
    volatility = _clamp(stddev_days, 0, 30) * Decimal("0.5")
    promises = Decimal(broken_promise_count) * Decimal(10)
    open_overdue = Decimal(overdue_invoice_count) * Decimal(3)

    raw = Decimal(100) - punctuality - volatility - promises - open_overdue
    return int(_clamp(raw, 0, 100).to_integral_value())


def _clamp(value: Decimal, low: int, high: int) -> Decimal:
    return max(Decimal(low), min(value, Decimal(high)))
