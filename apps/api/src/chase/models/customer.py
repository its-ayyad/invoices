"""``customers`` -- the provider's customer list, plus a cache of behaviour.

The aggregate columns below are a **cache**, recomputed by ``CustomerService``
after any sync that touches this customer's invoices or payments. They are never
the source for a money figure shown next to an invoice -- that comes from the
invoice rows themselves. ``metrics_computed_at`` makes staleness visible instead
of invisible.

``average_payment_delay_days``, ``payment_delay_stddev_days``, and
``payment_reliability_score`` are **all three NULL below 3 completed invoices** --
not just the score. A delay average computed from one invoice is a fabricated
fact, and Phase 4's policy rule P8 reads that column directly. The NULL is the
signal that rule P8b, not P8, applies (AI.md 2.1).

Phase 2 populates identity and the provider fields only; the behavioural columns
exist but stay NULL until Phase 3's metrics job.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, Index, Integer, Numeric, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import CITEXT
from sqlalchemy.orm import Mapped, mapped_column, relationship

from chase.db.base import Base, OrganizationScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin
from chase.models.enums import AccountingProviderName, pg_enum

if TYPE_CHECKING:
    from chase.models.invoice import Invoice
    from chase.models.payment import Payment


class Customer(Base, UUIDPrimaryKeyMixin, OrganizationScopedMixin, TimestampMixin):
    __tablename__ = "customers"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "provider",
            "external_id",
            name="uq_customers_org_provider_external",
        ),
        Index("ix_customers_organization_name", "organization_id", "name"),
        # Serves the "New" lookup. Partial: only rows with a value can match,
        # and on a mature ledger most rows are NULL baseline rows.
        Index(
            "ix_customers_organization_first_seen",
            "organization_id",
            "first_seen_at",
            postgresql_where=text("first_seen_at IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    provider: Mapped[AccountingProviderName] = mapped_column(
        pg_enum(AccountingProviderName, "accounting_provider"), nullable=False
    )
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    company_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    #: CITEXT for the same reason as `users.email`: this is the address a
    #: reminder is sent to, and case-sensitive comparison would treat one mailbox
    #: as two.
    email: Mapped[str | None] = mapped_column(CITEXT, nullable=True)
    phone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)

    # --- behavioural cache: Phase 3 populates these, Phase 2 leaves them NULL --
    average_payment_delay_days: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    payment_delay_stddev_days: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    payment_reliability_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    relationship_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)

    invoice_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    paid_invoice_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    total_invoiced: Mapped[Decimal] = mapped_column(
        Numeric(18, 4), nullable=False, server_default=text("0")
    )
    total_outstanding: Mapped[Decimal] = mapped_column(
        Numeric(18, 4), nullable=False, server_default=text("0")
    )
    last_payment_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metrics_computed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    #: **When Chase first observed this customer**, written once on INSERT and
    #: never on update -- re-syncing an existing customer cannot move it.
    #:
    #: `NULL` means *baseline*: the customer arrived in the initial full import,
    #: so Chase has no opinion about when they became new. Those customers are
    #: never shown as "New". Deriving newness from `created_at` or `updated_at`
    #: instead would mark the whole ledger new on first import, and would
    #: re-mark a customer every time a phone number changed.
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    #: The provider's own creation time (`MetaData.CreateTime`) -- the
    #: authoritative "customer since" date. Never our clock. `NULL` when the
    #: provider did not supply one, or before this customer's next sync.
    provider_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    #: Stale-write guard. An out-of-order page cannot overwrite newer data with
    #: older, because the upsert compares this before applying.
    provider_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    #: Provider-side deletion. Never a hard delete -- audit logs and, from
    #: Phase 5, sent messages reference these rows.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    invoices: Mapped[list[Invoice]] = relationship(back_populates="customer")
    payments: Mapped[list[Payment]] = relationship(back_populates="customer")

    @property
    def has_sufficient_history(self) -> bool:
        """Below 3 completed invoices, every derived statistic must stay NULL."""
        return self.paid_invoice_count >= 3


__all__ = ["Customer", "uuid"]
