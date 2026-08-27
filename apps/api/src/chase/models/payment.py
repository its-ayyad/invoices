"""``payments`` -- one row per invoice-linked allocation.

A provider payment can span several invoices. We store **one row per
allocation**, which is why ``invoice_id`` is part of the natural key:

    U (organization_id, provider, external_id, invoice_id)

Putting the invoice in the key is what makes split payments idempotent. Without
it, a single QuickBooks payment settling three invoices would collide with
itself on re-sync and only one allocation would survive -- silently understating
what the customer actually paid.

``invoice_id`` is nullable because a provider payment may be unapplied (a credit
on account with no invoice yet). Those rows are retained rather than dropped:
they are real money, and Phase 3 needs them to compute a customer's balance
honestly.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from chase.db.base import Base, OrganizationScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin
from chase.models.enums import AccountingProviderName, pg_enum

if TYPE_CHECKING:
    from chase.models.customer import Customer
    from chase.models.invoice import Invoice


class Payment(Base, UUIDPrimaryKeyMixin, OrganizationScopedMixin, TimestampMixin):
    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "provider",
            "external_id",
            "invoice_id",
            name="uq_payments_org_provider_external_invoice",
        ),
        Index("ix_payments_organization_invoice", "organization_id", "invoice_id"),
        Index(
            "ix_payments_organization_customer_paid",
            "organization_id",
            "customer_id",
            "paid_at",
        ),
    )

    provider: Mapped[AccountingProviderName] = mapped_column(
        pg_enum(AccountingProviderName, "accounting_provider"), nullable=False
    )
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)

    #: Nullable: an unapplied payment is money received against no invoice.
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("invoices.id", ondelete="CASCADE"), nullable=True
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False
    )

    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)

    #: When the customer paid, per the provider -- not when we learned of it.
    #: Phase 3's payment-delay statistics are computed from this against the
    #: invoice due date, so using our own clock here would measure our sync
    #: latency rather than the customer's behaviour.
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    provider_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    invoice: Mapped[Invoice | None] = relationship(back_populates="payments")
    customer: Mapped[Customer] = relationship(back_populates="payments")
