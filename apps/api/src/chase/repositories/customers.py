"""``customers`` read access -- the list, the profile, and its live money position.

The behavioural columns on `customers` are a **cache**, recomputed after a sync
(`repositories/metrics.py`). This module reads them for list sorting and profile
display, and computes the *money* position live from invoice rows -- because a
figure showing what a customer owes must never be a cached number that a failed
recompute could silently leave stale.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from chase.core.pagination import Cursor, Direction, clamp_limit, keyset_after, order_by
from chase.models.customer import Customer
from chase.models.invoice import Invoice
from chase.models.payment import Payment
from chase.repositories.invoices import collectable

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import InstrumentedAttribute

CustomerSort = Literal[
    "-total_outstanding", "name", "-payment_reliability_score", "-average_payment_delay_days"
]

#: Allowlisted sorts -> (column, direction). Nulls always sort last, which
#: `core.pagination.order_by` enforces: on a real ledger most customers have no
#: score, and PostgreSQL's default (nulls first on DESC) would present "unknown"
#: as if it were "worst".
CUSTOMER_SORTS: dict[str, tuple[str, Direction]] = {
    "-total_outstanding": ("total_outstanding", "desc"),
    "name": ("name", "asc"),
    "-payment_reliability_score": ("payment_reliability_score", "desc"),
    "-average_payment_delay_days": ("average_payment_delay_days", "desc"),
}


@dataclass(frozen=True, slots=True)
class CustomerPosition:
    """A customer's live money position, per currency.

    Computed from invoice rows rather than read from the cached columns: this is
    what someone owes, and it must not be able to go stale.
    """

    currency: str
    outstanding: Decimal
    overdue: Decimal
    open_count: int
    overdue_count: int


class CustomerRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_page(
        self,
        organization_id: uuid.UUID,
        *,
        search: str | None = None,
        sort: str = "-total_outstanding",
        limit: int | None = None,
        cursor: Cursor | None = None,
    ) -> tuple[Sequence[Customer], bool]:
        effective_limit = clamp_limit(limit)
        column_name, direction = CUSTOMER_SORTS[sort]
        column: InstrumentedAttribute[Any] = getattr(Customer, column_name)

        criteria: list[Any] = [
            Customer.organization_id == organization_id,
            Customer.deleted_at.is_(None),
        ]
        if search:
            pattern = f"%{search}%"
            criteria.append(
                or_(
                    Customer.name.ilike(pattern),
                    Customer.company_name.ilike(pattern),
                    Customer.email.ilike(pattern),
                )
            )

        statement = select(Customer).where(*criteria)

        if cursor is not None:
            statement = statement.where(
                keyset_after(
                    column, direction, Customer.id, cursor, _coerce(column_name, cursor.key)
                )
            )

        statement = statement.order_by(*order_by(column, direction, Customer.id)).limit(
            effective_limit + 1
        )

        rows = list((await self._session.execute(statement)).scalars().all())
        return rows[:effective_limit], len(rows) > effective_limit

    async def get(self, organization_id: uuid.UUID, customer_id: uuid.UUID) -> Customer | None:
        statement = select(Customer).where(
            Customer.organization_id == organization_id,
            Customer.id == customer_id,
            Customer.deleted_at.is_(None),
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def position(
        self, organization_id: uuid.UUID, customer_id: uuid.UUID, *, today: date
    ) -> list[CustomerPosition]:
        """What this customer owes right now, per currency, from invoice rows."""
        is_overdue = Invoice.due_date < today
        statement = (
            select(
                Invoice.currency,
                func.coalesce(func.sum(Invoice.balance), 0),
                func.coalesce(func.sum(Invoice.balance).filter(is_overdue), 0),
                func.count(),
                func.count().filter(is_overdue),
            )
            .where(
                Invoice.organization_id == organization_id,
                *collectable(organization_id),
                Invoice.customer_id == customer_id,
            )
            .group_by(Invoice.currency)
            .order_by(Invoice.currency)
        )
        return [
            CustomerPosition(
                currency=row[0],
                outstanding=row[1],
                overdue=row[2],
                open_count=int(row[3]),
                overdue_count=int(row[4]),
            )
            for row in (await self._session.execute(statement)).tuples().all()
        ]

    async def payments_page(
        self,
        organization_id: uuid.UUID,
        customer_id: uuid.UUID,
        *,
        limit: int | None = None,
        cursor: Cursor | None = None,
    ) -> tuple[Sequence[Payment], bool]:
        """This customer's payments, newest first, including unapplied ones.

        An unapplied payment (``invoice_id IS NULL``) is a credit on account with
        no invoice yet. It is real money and is kept: dropping it would
        understate what the customer has actually paid.
        """
        effective_limit = clamp_limit(limit)
        column: InstrumentedAttribute[Any] = Payment.paid_at

        statement = select(Payment).where(
            Payment.organization_id == organization_id,
            Payment.customer_id == customer_id,
            Payment.deleted_at.is_(None),
        )
        if cursor is not None:
            anchor = None if cursor.key is None else _parse_datetime(cursor.key)
            statement = statement.where(keyset_after(column, "desc", Payment.id, cursor, anchor))

        statement = (
            statement.options(selectinload(Payment.invoice))
            .order_by(*order_by(column, "desc", Payment.id))
            .limit(effective_limit + 1)
        )

        rows = list((await self._session.execute(statement)).scalars().unique().all())
        return rows[:effective_limit], len(rows) > effective_limit

    async def exists(self, organization_id: uuid.UUID, customer_id: uuid.UUID) -> bool:
        """Used by routes that filter by customer, so an unknown id is a 404.

        404 rather than 403 for another organization's customer: a 403 would
        confirm the id exists and turn UUIDs into an enumeration oracle.
        """
        statement = (
            select(func.count())
            .select_from(Customer)
            .where(
                Customer.organization_id == organization_id,
                Customer.id == customer_id,
                Customer.deleted_at.is_(None),
            )
        )
        return bool(await self._session.scalar(statement))


def _coerce(column_name: str, key: str | None) -> Any:
    if key is None:
        return None
    if column_name in ("total_outstanding", "average_payment_delay_days"):
        return Decimal(key)
    if column_name == "payment_reliability_score":
        return int(key)
    return key


def _parse_datetime(key: str) -> Any:
    from datetime import datetime

    return datetime.fromisoformat(key)
