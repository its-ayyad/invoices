"""``webhook_events`` -- the duplicate-delivery defence, in one constraint.

This table is in Phase 1 on its own merits, not borrowed from a later phase: the
Clerk webhook consumer needs ``U (provider, external_event_id)`` from its first
commit, and that constraint *is* the mechanism. Everything else in this file is
retry bookkeeping.

Every provider we integrate re-delivers on any non-2xx, on timeouts, and
sometimes on success. A duplicate delivery collides on the unique index and
becomes a no-op; a handler that instead tried to be idempotent by inspecting
domain state would have to get it right independently for every event type.

All four provider values exist from the start (plan C11) even though only
``CLERK`` is written before Phase 2 -- adding an enum value later requires a
standalone non-transactional migration, and there is no reason to pay that three
more times.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from chase.db.base import Base, UUIDPrimaryKeyMixin
from chase.models.enums import WebhookProvider, WebhookStatus, pg_enum


class WebhookEvent(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "webhook_events"
    __table_args__ = (
        # The whole duplicate-webhook defence.
        Index(
            "uq_webhook_events_provider_external_id",
            "provider",
            "external_event_id",
            unique=True,
        ),
        Index("ix_webhook_events_status_received", "status", "received_at"),
    )

    provider: Mapped[WebhookProvider] = mapped_column(
        pg_enum(WebhookProvider, "webhook_provider"), nullable=False
    )
    external_event_id: Mapped[str] = mapped_column(String(255), nullable=False)

    #: Unresolvable at receipt for several providers -- a Clerk ``user.created``
    #: names no organization, and a QuickBooks notification names a realm we have
    #: to look up. Nullable rather than guessed.
    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
    )

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    #: Recorded rather than assumed. A row with ``signature_valid = false`` is
    #: evidence of a forgery attempt worth alerting on; discarding the event
    #: entirely would leave nothing to alert on.
    signature_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    status: Mapped[WebhookStatus] = mapped_column(
        pg_enum(WebhookStatus, "webhook_status"), nullable=False, default=WebhookStatus.RECEIVED
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
