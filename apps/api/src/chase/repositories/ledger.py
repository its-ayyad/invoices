"""Read helpers over the synced ledger.

Phase 2 needs exactly one thing from the ledger for the UI: how much was
imported. The real read paths -- filters, cursors, `/invoices/summary` -- are
Phase 3's `InvoiceService` and `CustomerService`, and building them now would be
building against a UI that does not exist.

Shaped as a repository class rather than a module function so that
`organization_id` is the mandatory first argument, per the convention every
other repository follows (SECURITY 3, layer 1). The org-scope lint rule caught
the module-function form and it was right to: a helper that takes the session
first is one refactor away from someone dropping the filter.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from chase.models.customer import Customer
from chase.models.invoice import Invoice
from chase.models.payment import Payment

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class LedgerCounts:
    customers: int
    invoices: int
    payments: int


class LedgerRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def counts(self, organization_id: uuid.UUID) -> LedgerCounts:
        """Row counts for the integrations screen.

        Excludes soft-deleted rows: a user reading "1,204 invoices" expects the
        number they would see in QuickBooks, not that plus everything ever
        removed from it.
        """
        customers = await self._session.scalar(
            select(func.count())
            .select_from(Customer)
            .where(Customer.organization_id == organization_id, Customer.deleted_at.is_(None))
        )
        invoices = await self._session.scalar(
            select(func.count())
            .select_from(Invoice)
            .where(Invoice.organization_id == organization_id, Invoice.deleted_at.is_(None))
        )
        payments = await self._session.scalar(
            select(func.count())
            .select_from(Payment)
            .where(Payment.organization_id == organization_id, Payment.deleted_at.is_(None))
        )
        return LedgerCounts(
            customers=int(customers or 0),
            invoices=int(invoices or 0),
            payments=int(payments or 0),
        )
