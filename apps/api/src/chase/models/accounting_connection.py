"""``accounting_connections`` -- one live link between an organization and a ledger.

Two partial unique indexes carry the security of this table, and both are worth
reading as rules rather than as schema:

* ``U (organization_id, provider) WHERE status <> 'DISCONNECTED'`` -- one live
  connection per organization per provider. Disconnected rows are retained
  (audit logs reference them) and deliberately excluded so a reconnect is
  possible.

* ``U (provider, external_company_id) WHERE status = 'CONNECTED'`` -- **blocks
  two Chase organizations from connecting the same QuickBooks company.** Without
  it, one tenant's users would see another's invoices through the sync path, and
  no amount of row-level security would catch it: both sets of rows would
  legitimately belong to their own organizations. The leak happens upstream of
  every isolation control we have.

Token columns are ``BYTEA`` ciphertext, never ``TEXT`` (SECURITY 4).
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ARRAY, DateTime, Index, LargeBinary, SmallInteger, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from chase.db.base import Base, OrganizationScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin
from chase.models.enums import AccountingProviderName, ConnectionStatus, pg_enum

if TYPE_CHECKING:
    from chase.models.sync_job import SyncJob


class AccountingConnection(Base, UUIDPrimaryKeyMixin, OrganizationScopedMixin, TimestampMixin):
    __tablename__ = "accounting_connections"
    __table_args__ = (
        Index(
            "uq_accounting_connections_org_provider_live",
            "organization_id",
            "provider",
            unique=True,
            postgresql_where=text("status <> 'DISCONNECTED'"),
        ),
        Index(
            "uq_accounting_connections_provider_company",
            "provider",
            "external_company_id",
            unique=True,
            postgresql_where=text("status = 'CONNECTED'"),
        ),
        Index("ix_accounting_connections_status_synced", "status", "last_synced_at"),
    )

    provider: Mapped[AccountingProviderName] = mapped_column(
        pg_enum(AccountingProviderName, "accounting_provider"), nullable=False
    )

    #: QuickBooks ``realmId``. Provider-neutral name because a Xero adapter would
    #: put a tenant id here without a schema change.
    external_company_id: Mapped[str] = mapped_column(String(64), nullable=False)

    #: Display-only, refreshed on sync. Never used to make a decision -- the
    #: realm id is the identity.
    company_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    access_token_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    refresh_token_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    #: Supports key rotation by re-wrap, with no downtime migration.
    key_version: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)

    access_token_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    #: Nullable because Intuit's refresh-token expiry is only reported on some
    #: responses. A null here means "unknown", which the keep-alive sweep treats
    #: as "refresh on the normal cadence" rather than as "never expires".
    refresh_token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    status: Mapped[ConnectionStatus] = mapped_column(
        pg_enum(ConnectionStatus, "connection_status"),
        nullable=False,
        default=ConnectionStatus.CONNECTED,
    )
    #: Operator-facing, never customer-facing. Truncated on write.
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: Drives the CDC-window guard: a connection idle longer than the provider's
    #: 30-day lookback cannot be caught up incrementally at all.
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The incremental watermark. Distinct from last_synced_at: this is the
    #: provider's clock, that one is ours.
    last_cdc_watermark: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    scopes: Mapped[list[str]] = mapped_column(
        ARRAY(String), nullable=False, server_default=text("'{}'::varchar[]")
    )

    connected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    sync_jobs: Mapped[list[SyncJob]] = relationship(
        back_populates="connection", cascade="all, delete-orphan"
    )

    @property
    def is_live(self) -> bool:
        return self.status is ConnectionStatus.CONNECTED
