"""``invoices`` read access -- the shared predicates and every receivables query.

**One definition of "collectable", one definition of "overdue".** Both appear in
the summary, the aging profile, the list filter, the Needs Attention ranking, the
per-customer aggregate, and the reliability score's overdue term. Six copies of a
business rule about money is six chances to diverge, and a divergence here is a
dashboard that disagrees with itself.

They are composed as SQLAlchemy criteria rather than pasted SQL strings, so the
planner still sees ``ix_invoices_organization_open_due`` and mypy still checks the
columns.

**``today`` is always passed in, never ``CURRENT_DATE``.** Overdue-ness is
evaluated in the organization's timezone (DATA_MODEL 4.4); ``CURRENT_DATE`` is the
database server's date, and an organization in Auckland and one in Los Angeles
disagree about what is overdue for roughly nineteen hours of every day.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import Select, and_, case, func, literal, or_, select
from sqlalchemy.orm import selectinload

from chase.core.pagination import (
    Cursor,
    Direction,
    clamp_limit,
    keyset_after,
    order_by,
)
from chase.models.customer import Customer
from chase.models.enums import InvoiceStatus
from chase.models.invoice import Invoice

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import InstrumentedAttribute

#: Statuses that can still be collected. `DRAFT` was never issued to anyone and
#: `VOID` is cancelled -- neither is money owed.
OPEN_STATUSES = (InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID)

#: Aging buckets, hard-coded in Phase 3 by decision D2. Upper bound `None` means
#: unbounded. The `no_due_date` bucket is deliberately NOT here: it is not an age
#: at all, and folding it in would state that such an invoice is overdue.
AGING_BUCKETS: tuple[tuple[str, int, int | None], ...] = (
    ("1_30", 1, 30),
    ("31_60", 31, 60),
    ("61_90", 61, 90),
    ("90_plus", 91, None),
)

InvoiceSort = Literal["due_date", "-due_date", "balance", "-balance", "-issue_date"]

#: Allowlisted sorts -> (column, direction). No generic filter DSL, and no way
#: for a client to name an arbitrary column (API 2).
INVOICE_SORTS: dict[str, tuple[str, Direction]] = {
    "due_date": ("due_date", "asc"),
    "-due_date": ("due_date", "desc"),
    "balance": ("balance", "asc"),
    "-balance": ("balance", "desc"),
    "-issue_date": ("issue_date", "desc"),
}

StatusFilter = Literal["all", "open", "overdue", "due_soon", "paid", "no_due_date"]


# ---------------------------------------------------------------------------
# The shared predicates
# ---------------------------------------------------------------------------


def collectable(organization_id: uuid.UUID) -> list[Any]:
    """Open, undeleted, and with money still owed. Says nothing about lateness."""
    return [
        Invoice.organization_id == organization_id,
        Invoice.deleted_at.is_(None),
        Invoice.status.in_(OPEN_STATUSES),
        Invoice.balance > 0,
    ]


def overdue(organization_id: uuid.UUID, today: date) -> list[Any]:
    """Collectable, and past its due date in the organization's timezone.

    A null ``due_date`` makes ``due_date < today`` evaluate to NULL rather than
    TRUE, so such an invoice excludes itself here by SQL's own three-valued
    logic -- with no special-casing written, which is the point. Adding a
    ``COALESCE`` that treated a missing date as ancient would be the bug.
    """
    return [*collectable(organization_id), Invoice.due_date < today]


def days_overdue_expression(today: date) -> Any:
    """``today - due_date`` in whole days, or NULL when there is no due date.

    NULL, **never 0**. In the API and in Phase 4's fact blob, "no due date on
    record" and "due today" are different facts and must stay distinguishable
    (AI.md 2.1, policy rule P5a).
    """
    return case(
        (Invoice.due_date.is_(None), literal(None)),
        else_=func.cast(literal(today), Invoice.due_date.type) - Invoice.due_date,
    )


# ---------------------------------------------------------------------------
# Result shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CurrencyAmount:
    currency: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class ReceivablesSummary:
    """One currency's worth of receivables. Never a cross-currency total."""

    currency: str
    outstanding: Decimal
    overdue: Decimal
    #: A highlight within `not_yet_due`, not a separate slice.
    due_soon: Decimal
    #: Has a due date that has not passed. `overdue + not_yet_due +
    #: no_due_date == outstanding`, exactly.
    not_yet_due: Decimal
    no_due_date: Decimal
    open_count: int
    overdue_count: int
    due_soon_count: int
    no_due_date_count: int


@dataclass(frozen=True, slots=True)
class AgingProfile:
    currency: str
    #: bucket key -> (amount, count). Keys are `AGING_BUCKETS` plus `no_due_date`.
    buckets: dict[str, tuple[Decimal, int]]


@dataclass(frozen=True, slots=True)
class AttentionRow:
    invoice: Invoice
    customer_name: str
    days_overdue: int | None
    exposure: Decimal


class InvoiceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # -- Aggregates --------------------------------------------------------

    async def summary(
        self, organization_id: uuid.UUID, *, today: date, due_soon_days: int
    ) -> list[ReceivablesSummary]:
        """Every headline figure in one pass, grouped by currency.

        Conditional aggregates rather than six round trips: the dashboard's
        headline should be one index scan, and six queries against a table being
        rewritten by background sync could disagree with each other.
        """
        soon = date.fromordinal(today.toordinal() + due_soon_days)

        is_overdue = Invoice.due_date < today
        is_due_soon = and_(Invoice.due_date >= today, Invoice.due_date <= soon)
        no_due = Invoice.due_date.is_(None)
        # `not_yet_due` is everything with a due date that has not passed --
        # which INCLUDES the due-soon window. The three partition members are
        # overdue / not_yet_due / no_due_date, and they must sum exactly to
        # outstanding; `due_soon` is a highlight *within* not_yet_due, not a
        # fourth slice. Excluding it here silently loses that money from the
        # identity, which is the kind of arithmetic error that destroys trust
        # in an AR report.
        not_yet_due = Invoice.due_date >= today

        statement = (
            select(
                Invoice.currency,
                func.coalesce(func.sum(Invoice.balance), 0),
                func.coalesce(func.sum(Invoice.balance).filter(is_overdue), 0),
                func.coalesce(func.sum(Invoice.balance).filter(is_due_soon), 0),
                func.coalesce(func.sum(Invoice.balance).filter(not_yet_due), 0),
                func.coalesce(func.sum(Invoice.balance).filter(no_due), 0),
                func.count(),
                func.count().filter(is_overdue),
                func.count().filter(is_due_soon),
                func.count().filter(no_due),
            )
            .where(Invoice.organization_id == organization_id, *collectable(organization_id))
            .group_by(Invoice.currency)
            .order_by(Invoice.currency)
        )

        rows = (await self._session.execute(statement)).tuples().all()
        return [
            ReceivablesSummary(
                currency=row[0],
                outstanding=row[1],
                overdue=row[2],
                due_soon=row[3],
                not_yet_due=row[4],
                no_due_date=row[5],
                open_count=row[6],
                overdue_count=row[7],
                due_soon_count=row[8],
                no_due_date_count=row[9],
            )
            for row in rows
        ]

    async def aging(self, organization_id: uuid.UUID, *, today: date) -> list[AgingProfile]:
        """Overdue money split by how late it is, per currency.

        The five buckets sum exactly to the ``overdue`` figure from `summary`;
        that identity is asserted by test, because a reconciliation error in an
        AR aging report destroys trust faster than a missing feature does.
        """
        age = func.cast(literal(today), Invoice.due_date.type) - Invoice.due_date

        selections: list[Any] = [Invoice.currency]
        for _key, low, high in AGING_BUCKETS:
            window = age >= low if high is None else and_(age >= low, age <= high)
            selections.append(func.coalesce(func.sum(Invoice.balance).filter(window), 0))
            selections.append(func.count().filter(window))

        no_due = Invoice.due_date.is_(None)
        selections.append(func.coalesce(func.sum(Invoice.balance).filter(no_due), 0))
        selections.append(func.count().filter(no_due))

        statement = (
            select(*selections)
            .where(Invoice.organization_id == organization_id, *collectable(organization_id))
            .group_by(Invoice.currency)
            .order_by(Invoice.currency)
        )

        profiles: list[AgingProfile] = []
        for row in (await self._session.execute(statement)).tuples().all():
            buckets: dict[str, tuple[Decimal, int]] = {}
            offset = 1
            for key, _low, _high in AGING_BUCKETS:
                buckets[key] = (row[offset], int(row[offset + 1]))
                offset += 2
            buckets["no_due_date"] = (row[offset], int(row[offset + 1]))
            profiles.append(AgingProfile(currency=row[0], buckets=buckets))
        return profiles

    # -- Needs Attention ---------------------------------------------------

    async def attention(
        self,
        organization_id: uuid.UUID,
        *,
        today: date,
        no_due_date_age_days: int,
        limit: int = 10,
    ) -> list[AttentionRow]:
        """The deterministic shortlist: ``balance x age_weight``, highest first.

        Phase 4 replaces this ranker with the decision engine. It is kept in one
        place, computed from stored columns only, and its reason travels as
        structured data so the response shape survives that replacement.

        An invoice with no due date is eligible only once it has aged past
        ``COLLECTION_NO_DUE_DATE_AGE_DAYS`` since issue -- it is not overdue, but
        it is still unpaid money and must not be invisible.
        """
        age = func.cast(literal(today), Invoice.due_date.type) - Invoice.due_date
        issue_age = func.cast(literal(today), Invoice.issue_date.type) - Invoice.issue_date

        weight = case(
            (Invoice.due_date.is_(None), literal(Decimal("0.5"))),
            (age <= 0, literal(Decimal("0"))),
            (age <= 30, literal(Decimal("1.0"))),
            (age <= 60, literal(Decimal("1.5"))),
            (age <= 90, literal(Decimal("2.0"))),
            else_=literal(Decimal("2.5")),
        )
        exposure = Invoice.balance * weight

        eligible = or_(
            Invoice.due_date < today,
            and_(Invoice.due_date.is_(None), issue_age >= no_due_date_age_days),
        )

        statement = (
            select(Invoice, Customer.name, days_overdue_expression(today), exposure)
            .join(
                Customer,
                and_(
                    Customer.id == Invoice.customer_id,
                    # Both sides carry the organization. RLS would catch a leak,
                    # but a join that relies on RLS to be correct is one
                    # `SET ROLE` away from being wrong.
                    Customer.organization_id == organization_id,
                ),
            )
            # `collectable` already carries the organization filter; it is
            # repeated explicitly because this is the one query in the module
            # that joins two org-owned tables, and layer 2 of the isolation
            # controls reads the query site rather than following the helper.
            .where(
                Invoice.organization_id == organization_id,
                *collectable(organization_id),
                eligible,
            )
            # The response builder reads `invoice.customer`; without this the
            # lazy load happens outside the greenlet and raises MissingGreenlet.
            .options(selectinload(Invoice.customer))
            .order_by(exposure.desc(), Invoice.id.asc())
            .limit(limit)
        )

        return [
            AttentionRow(
                invoice=row[0],
                customer_name=row[1],
                days_overdue=None if row[2] is None else int(row[2]),
                exposure=row[3],
            )
            for row in (await self._session.execute(statement)).tuples().all()
        ]

    # -- List and detail ---------------------------------------------------

    def _filtered(
        self,
        organization_id: uuid.UUID,
        *,
        today: date,
        due_soon_days: int,
        status: StatusFilter,
        customer_id: uuid.UUID | None,
        search: str | None,
        min_amount: Decimal | None,
        currency: str | None,
    ) -> Select[Any]:
        criteria: list[Any] = [
            Invoice.organization_id == organization_id,
            Invoice.deleted_at.is_(None),
        ]

        match status:
            case "all":
                pass
            case "open":
                criteria += [Invoice.status.in_(OPEN_STATUSES), Invoice.balance > 0]
            case "overdue":
                criteria += [
                    Invoice.status.in_(OPEN_STATUSES),
                    Invoice.balance > 0,
                    Invoice.due_date < today,
                ]
            case "due_soon":
                soon = date.fromordinal(today.toordinal() + due_soon_days)
                criteria += [
                    Invoice.status.in_(OPEN_STATUSES),
                    Invoice.balance > 0,
                    Invoice.due_date >= today,
                    Invoice.due_date <= soon,
                ]
            case "paid":
                criteria.append(Invoice.status == InvoiceStatus.PAID)
            case "no_due_date":
                criteria += [
                    Invoice.status.in_(OPEN_STATUSES),
                    Invoice.balance > 0,
                    Invoice.due_date.is_(None),
                ]

        if customer_id is not None:
            criteria.append(Invoice.customer_id == customer_id)
        if min_amount is not None:
            # Against `balance`, not `amount`: the user is filtering by what is
            # still owed, not by what the invoice was originally worth.
            criteria.append(Invoice.balance >= min_amount)
        if currency is not None:
            criteria.append(Invoice.currency == currency)
        if search:
            pattern = f"%{search}%"
            criteria.append(
                or_(
                    Invoice.invoice_number.ilike(f"{search}%"),
                    Customer.name.ilike(pattern),
                )
            )

        return (
            select(Invoice)
            .join(
                Customer,
                and_(
                    Customer.id == Invoice.customer_id,
                    Customer.organization_id == organization_id,
                ),
            )
            .where(*criteria)
        )

    async def list_page(
        self,
        organization_id: uuid.UUID,
        *,
        today: date,
        due_soon_days: int,
        status: StatusFilter = "all",
        customer_id: uuid.UUID | None = None,
        search: str | None = None,
        min_amount: Decimal | None = None,
        currency: str | None = None,
        sort: str = "due_date",
        limit: int | None = None,
        cursor: Cursor | None = None,
    ) -> tuple[Sequence[Invoice], bool]:
        """One keyset page, plus whether another exists.

        Fetches ``limit + 1`` and reports the overflow rather than running a
        second COUNT -- the count would be both slower and wrong under
        concurrent sync.
        """
        effective_limit = clamp_limit(limit)
        column_name, direction = INVOICE_SORTS[sort]
        column: InstrumentedAttribute[Any] = getattr(Invoice, column_name)

        statement = self._filtered(
            organization_id,
            today=today,
            due_soon_days=due_soon_days,
            status=status,
            customer_id=customer_id,
            search=search,
            min_amount=min_amount,
            currency=currency,
        )

        if cursor is not None:
            statement = statement.where(
                keyset_after(
                    column, direction, Invoice.id, cursor, _coerce(column_name, cursor.key)
                )
            )

        statement = (
            statement.options(selectinload(Invoice.customer))
            .order_by(*order_by(column, direction, Invoice.id))
            .limit(effective_limit + 1)
        )

        rows = list((await self._session.execute(statement)).scalars().unique().all())
        return rows[:effective_limit], len(rows) > effective_limit

    async def get(self, organization_id: uuid.UUID, invoice_id: uuid.UUID) -> Invoice | None:
        """One invoice with its customer and payment allocations.

        Soft-deleted rows are invisible here, so the router's 404 covers both
        "never existed" and "the provider removed it" without distinguishing.
        """
        statement = (
            select(Invoice)
            .where(
                Invoice.organization_id == organization_id,
                Invoice.id == invoice_id,
                Invoice.deleted_at.is_(None),
            )
            .options(selectinload(Invoice.customer), selectinload(Invoice.payments))
        )
        return (await self._session.execute(statement)).scalars().unique().one_or_none()


def _coerce(column_name: str, key: str | None) -> Any:
    """Turn a cursor key back into the column's Python type.

    The repository knows the column types; `core.pagination` deliberately does
    not, so this conversion lives here rather than leaking model knowledge into
    the cursor module.
    """
    if key is None:
        return None
    if column_name in ("due_date", "issue_date"):
        return date.fromisoformat(key)
    return Decimal(key)
