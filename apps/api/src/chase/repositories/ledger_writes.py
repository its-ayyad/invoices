"""Upserts for the synced ledger -- and the stale-write guard that protects it.

Every write here goes through ``ON CONFLICT DO UPDATE`` on the natural key, so a
re-sync is idempotent by construction rather than by the caller remembering to
check first.

**The `provider_updated_at` guard is the load-bearing part.** Pages can arrive
out of order: a retry after a 429, a webhook-triggered targeted fetch racing a
scheduled sweep, two workers on adjacent pages. Without the guard, an older page
landing second silently overwrites newer data -- a balance reverting to a figure
the customer already paid down, with nothing in the logs to say so. The
``WHERE`` clause on each ``DO UPDATE`` is what makes that impossible.

Sync writes as the application role, subject to RLS like everything else. These
are sync methods: the worker uses the sync engine (ARCHITECTURE §3.3).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from chase.core.clock import utc_now
from chase.core.ids import new_id
from chase.models.customer import Customer
from chase.models.enums import AccountingProviderName
from chase.models.invoice import Invoice
from chase.models.payment import Payment

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from chase.providers.accounting.base import RawCustomer, RawInvoice, RawPayment


@dataclass
class UpsertResult:
    written: int = 0
    skipped_stale: int = 0
    skipped_unknown_parent: int = 0

    def __add__(self, other: UpsertResult) -> UpsertResult:
        return UpsertResult(
            self.written + other.written,
            self.skipped_stale + other.skipped_stale,
            self.skipped_unknown_parent + other.skipped_unknown_parent,
        )


def _newer_than_stored(column: Any, incoming: Any) -> Any:
    """The stale-write predicate, in one place.

    ``IS NULL`` on either side counts as "apply it": a row we have never stamped,
    or an incoming record the provider did not stamp, should not be frozen out
    forever by a comparison that can only be false.
    """
    return (column.is_(None)) | (incoming.is_(None)) | (column <= incoming)


class LedgerWriteRepository:
    """Sync-side writes. All org-scoped, all idempotent."""

    def __init__(self, session: Session) -> None:
        self._session = session

    # -- Customers ---------------------------------------------------------

    def upsert_customers(
        self,
        organization_id: uuid.UUID,
        provider: AccountingProviderName,
        records: tuple[RawCustomer, ...],
        *,
        is_baseline_import: bool = False,
    ) -> UpsertResult:
        """Upsert customers, recording when Chase first saw each one.

        ``is_baseline_import`` is True for a connection's very first sync. Those
        customers get ``first_seen_at = NULL``: they were already in the ledger
        when Chase arrived, so Chase has no opinion about when they became new
        to the business, and marking a whole imported ledger "New" would make
        the badge meaningless on day one.

        Afterwards every genuinely new INSERT is stamped. The stamp is written
        **only in the VALUES clause** -- ``ON CONFLICT DO UPDATE`` deliberately
        omits it, so re-syncing an existing customer, or a webhook firing
        because their phone number changed, cannot reset it.
        """
        result = UpsertResult()
        now = utc_now()
        first_seen = None if is_baseline_import else now

        for record in records:
            statement = (
                pg_insert(Customer)
                .values(
                    id=new_id(),
                    organization_id=organization_id,
                    provider=provider,
                    external_id=record.external_id,
                    name=record.name,
                    company_name=record.company_name,
                    email=record.email,
                    phone=record.phone,
                    currency=record.currency,
                    first_seen_at=first_seen,
                    provider_created_at=record.provider_created_at,
                    provider_updated_at=record.provider_updated_at,
                    last_synced_at=now,
                    deleted_at=now if record.deleted else None,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    index_elements=[
                        Customer.organization_id,
                        Customer.provider,
                        Customer.external_id,
                    ],
                    set_={
                        "name": record.name,
                        "company_name": record.company_name,
                        "email": record.email,
                        "phone": record.phone,
                        "currency": record.currency,
                        # `first_seen_at` is absent on purpose: it is set once,
                        # on insert, and an update must never move it.
                        "provider_created_at": record.provider_created_at,
                        "provider_updated_at": record.provider_updated_at,
                        "last_synced_at": now,
                        "deleted_at": now if record.deleted else None,
                        "updated_at": now,
                    },
                    where=_newer_than_stored(
                        Customer.provider_updated_at,
                        pg_insert(Customer).excluded.provider_updated_at,
                    ),
                )
                .returning(Customer.id)
            )
            written = self._session.execute(statement).scalar_one_or_none()
            if written is None:
                result.skipped_stale += 1
            else:
                result.written += 1
        return result

    # -- Invoices ----------------------------------------------------------

    def resolve_customer_ids(
        self, organization_id: uuid.UUID, provider: AccountingProviderName
    ) -> dict[str, uuid.UUID]:
        """External id -> internal id, for the whole organization.

        Loaded once per page rather than per row: an invoice page of 1000 would
        otherwise be 1000 extra round trips, and the map is small.
        """
        rows = (
            self._session.execute(
                select(Customer.external_id, Customer.id).where(
                    Customer.organization_id == organization_id,
                    Customer.provider == provider,
                )
            )
            .tuples()
            .all()
        )
        return dict(rows)

    def upsert_invoices(
        self,
        organization_id: uuid.UUID,
        provider: AccountingProviderName,
        records: tuple[RawInvoice, ...],
        customer_ids: dict[str, uuid.UUID],
    ) -> UpsertResult:
        result = UpsertResult()
        now = utc_now()

        for record in records:
            customer_id = customer_ids.get(record.customer_external_id)
            if customer_id is None:
                # The customer page has not landed yet, or the customer was
                # created after our snapshot. Skipping beats violating the
                # foreign key or inventing a placeholder customer -- the next
                # sync picks it up once the parent exists.
                result.skipped_unknown_parent += 1
                continue

            statement = (
                pg_insert(Invoice)
                .values(
                    id=new_id(),
                    organization_id=organization_id,
                    provider=provider,
                    external_id=record.external_id,
                    customer_id=customer_id,
                    invoice_number=record.invoice_number,
                    amount=record.amount,
                    balance=record.balance,
                    currency=record.currency,
                    issue_date=record.issue_date,
                    due_date=record.due_date,
                    status=record.status,
                    payment_link=record.payment_link,
                    provider_updated_at=record.provider_updated_at,
                    last_synced_at=now,
                    deleted_at=now if record.deleted else None,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    index_elements=[
                        Invoice.organization_id,
                        Invoice.provider,
                        Invoice.external_id,
                    ],
                    set_={
                        "customer_id": customer_id,
                        "invoice_number": record.invoice_number,
                        "amount": record.amount,
                        "balance": record.balance,
                        "currency": record.currency,
                        "issue_date": record.issue_date,
                        "due_date": record.due_date,
                        "status": record.status,
                        "payment_link": record.payment_link,
                        "provider_updated_at": record.provider_updated_at,
                        "last_synced_at": now,
                        "deleted_at": now if record.deleted else None,
                        "updated_at": now,
                    },
                    where=_newer_than_stored(
                        Invoice.provider_updated_at,
                        pg_insert(Invoice).excluded.provider_updated_at,
                    ),
                )
                .returning(Invoice.id)
            )
            written = self._session.execute(statement).scalar_one_or_none()
            if written is None:
                result.skipped_stale += 1
            else:
                result.written += 1
        return result

    # -- Payments ----------------------------------------------------------

    def resolve_invoice_ids(
        self, organization_id: uuid.UUID, provider: AccountingProviderName
    ) -> dict[str, uuid.UUID]:
        rows = (
            self._session.execute(
                select(Invoice.external_id, Invoice.id).where(
                    Invoice.organization_id == organization_id,
                    Invoice.provider == provider,
                )
            )
            .tuples()
            .all()
        )
        return dict(rows)

    def upsert_payments(
        self,
        organization_id: uuid.UUID,
        provider: AccountingProviderName,
        records: tuple[RawPayment, ...],
        customer_ids: dict[str, uuid.UUID],
        invoice_ids: dict[str, uuid.UUID],
    ) -> UpsertResult:
        """Upsert allocations.

        The natural key includes ``invoice_id``, which is what makes a split
        payment idempotent: one provider payment settling three invoices is three
        rows, and re-syncing updates all three rather than collapsing them.
        """
        result = UpsertResult()
        now = utc_now()

        for record in records:
            customer_id = customer_ids.get(record.customer_external_id)
            if customer_id is None:
                result.skipped_unknown_parent += 1
                continue

            invoice_id = (
                invoice_ids.get(record.invoice_external_id)
                if record.invoice_external_id is not None
                else None
            )
            if record.invoice_external_id is not None and invoice_id is None:
                # An allocation whose invoice we have not imported yet. Dropping
                # it would understate what the customer paid, so it waits.
                result.skipped_unknown_parent += 1
                continue

            statement = (
                pg_insert(Payment)
                .values(
                    id=new_id(),
                    organization_id=organization_id,
                    provider=provider,
                    external_id=record.external_id,
                    invoice_id=invoice_id,
                    customer_id=customer_id,
                    amount=record.amount,
                    currency=record.currency,
                    paid_at=record.paid_at,
                    provider_updated_at=record.provider_updated_at,
                    last_synced_at=now,
                    deleted_at=now if record.deleted else None,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    index_elements=[
                        Payment.organization_id,
                        Payment.provider,
                        Payment.external_id,
                        Payment.invoice_id,
                    ],
                    set_={
                        "customer_id": customer_id,
                        "amount": record.amount,
                        "currency": record.currency,
                        "paid_at": record.paid_at,
                        "provider_updated_at": record.provider_updated_at,
                        "last_synced_at": now,
                        "deleted_at": now if record.deleted else None,
                        "updated_at": now,
                    },
                    where=_newer_than_stored(
                        Payment.provider_updated_at,
                        pg_insert(Payment).excluded.provider_updated_at,
                    ),
                )
                .returning(Payment.id)
            )
            written = self._session.execute(statement).scalar_one_or_none()
            if written is None:
                result.skipped_stale += 1
            else:
                result.written += 1
        return result
