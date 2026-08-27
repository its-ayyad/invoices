"""``invoices`` -- and the two rules that govern this table absolutely.

**Invariant I1: the provider is truth for money.** ``amount``, ``balance``, and
``status`` are written ONLY by a sync path that read them from the accounting
provider. There is deliberately no API route that touches them -- the invariant
is enforced by the absence of the route, not by a guard inside one (API 3).

**Overdue is not a stored status.** ``status`` reflects provider payment state
only. Overdue-ness is derived:

    status IN ('OPEN','PARTIALLY_PAID') AND balance > 0
      AND due_date < today_in_org_timezone

Storing it would create a column that is wrong every night between a due date
passing and the next job run, and a second source of truth about money.

**A null ``due_date`` makes that predicate false, not true.** ``due_date < today``
evaluates to NULL -- not TRUE -- when ``due_date IS NULL``, so an invoice with no
due date excludes itself from every overdue query by SQL's own three-valued
logic, with no special-casing. Computed ``days_overdue`` is correspondingly
NULL, **never 0**: in the API and in Phase 4's fact blob, ``null`` and ``0`` mean
different things and must stay distinguishable.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from chase.db.base import Base, OrganizationScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin
from chase.models.enums import AccountingProviderName, InvoiceStatus, pg_enum

if TYPE_CHECKING:
    from chase.models.customer import Customer
    from chase.models.payment import Payment


class Invoice(Base, UUIDPrimaryKeyMixin, OrganizationScopedMixin, TimestampMixin):
    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "provider",
            "external_id",
            name="uq_invoices_org_provider_external",
        ),
        Index("ix_invoices_organization_status_due", "organization_id", "status", "due_date"),
        Index("ix_invoices_organization_customer", "organization_id", "customer_id"),
        # The partial index that serves the Action Center and the daily
        # evaluation sweep -- the two hottest queries in the product. Partial so
        # it stays small: paid, voided, and deleted invoices are the majority of
        # a mature ledger and none of them is ever collectable.
        Index(
            "ix_invoices_organization_open_due",
            "organization_id",
            "due_date",
            postgresql_where=text(
                "balance > 0 AND status IN ('OPEN','PARTIALLY_PAID') AND deleted_at IS NULL"
            ),
        ),
    )

    provider: Mapped[AccountingProviderName] = mapped_column(
        pg_enum(AccountingProviderName, "accounting_provider"), nullable=False
    )
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)

    customer_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("customers.id", ondelete="CASCADE"),
        nullable=False,
    )

    #: Provider ``DocNumber``. **Not unique** -- providers permit duplicates, and
    #: a unique constraint here would reject a legitimate ledger.
    invoice_number: Mapped[str | None] = mapped_column(String(64), nullable=True)

    #: NUMERIC(18,4), never float and never integer minor units: providers
    #: return decimals with varying scale, and binary floating point cannot
    #: represent them exactly.
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    balance: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    #: Stored exactly as the provider reports it (QB8). A foreign currency is
    #: never a reason to reject an invoice -- that would silently omit money the
    #: business is owed.
    currency: Mapped[str] = mapped_column(String(3), nullable=False)

    #: DATE, not TIMESTAMPTZ: these are calendar facts from the provider, not
    #: instants.
    issue_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: **Nullable** -- QuickBooks permits an invoice with no due date, and the
    #: whole null-handling contract above depends on this staying nullable.
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    status: Mapped[InvoiceStatus] = mapped_column(
        pg_enum(InvoiceStatus, "invoice_status"), nullable=False
    )

    payment_link: Mapped[str | None] = mapped_column(Text, nullable=True)

    provider_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    #: Set by Phase 4's promise/dispute rules. Declared now so the column exists
    #: when those land; nothing in Phase 2 writes it.
    collection_paused_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    customer: Mapped[Customer] = relationship(back_populates="invoices")
    payments: Mapped[list[Payment]] = relationship(back_populates="invoice")

    @property
    def is_collectable(self) -> bool:
        """Open with money owed. Says nothing about whether it is overdue."""
        return (
            self.deleted_at is None
            and self.status in (InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID)
            and self.balance > 0
        )
