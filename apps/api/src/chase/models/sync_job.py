"""``sync_jobs`` -- the lifecycle of one synchronization run.

**Sync is always a job, never a request** (ARCHITECTURE 7). Endpoints enqueue and
return an id; the UI polls. A full ledger import can take minutes, and an HTTP
request that waits for one is a timeout waiting to happen.

``cursor`` is the resumption point, written after **every page**. That is what
turns a killed worker from "start over" into "continue" -- and with
``task_acks_late`` already configured, a killed worker *will* see the task again.

``status`` distinguishes ``PARTIAL`` from ``FAILED`` deliberately: a run that
imported four pages and then hit a 429 has done real, checkpointed work, and
discarding it would mean re-fetching everything against the same rate limit that
just rejected us.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from chase.db.base import Base, OrganizationScopedMixin, UUIDPrimaryKeyMixin
from chase.models.enums import AccountingProviderName, SyncScope, SyncStatus, pg_enum

if TYPE_CHECKING:
    from chase.models.accounting_connection import AccountingConnection


class SyncJob(Base, UUIDPrimaryKeyMixin, OrganizationScopedMixin):
    __tablename__ = "sync_jobs"
    __table_args__ = (
        Index("ix_sync_jobs_organization_created", "organization_id", text("created_at DESC")),
        Index("ix_sync_jobs_connection_status", "connection_id", "status"),
    )

    connection_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("accounting_connections.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[AccountingProviderName] = mapped_column(
        pg_enum(AccountingProviderName, "accounting_provider"), nullable=False
    )
    scope: Mapped[SyncScope] = mapped_column(pg_enum(SyncScope, "sync_scope"), nullable=False)
    status: Mapped[SyncStatus] = mapped_column(
        pg_enum(SyncStatus, "sync_status"), nullable=False, default=SyncStatus.QUEUED
    )

    #: Checkpoint, written after every page. Provider-neutral shape: the QBO
    #: adapter stores start positions and watermarks under its own keys, and a
    #: Xero adapter would store something different with no schema change.
    cursor: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )

    records_synced: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    #: Operator-facing. Truncated on write -- a provider stack trace is neither
    #: useful nor bounded here, and the full detail is in the structured log.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    #: True when this run was forced because the connection had been idle longer
    #: than the provider's CDC lookback window -- incremental catch-up was
    #: impossible, not merely slow. Worth being visible in history.
    forced_full: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    connection: Mapped[AccountingConnection] = relationship(back_populates="sync_jobs")

    @property
    def is_terminal(self) -> bool:
        return self.status in (SyncStatus.SUCCEEDED, SyncStatus.PARTIAL, SyncStatus.FAILED)
