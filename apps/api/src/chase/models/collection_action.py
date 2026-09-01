"""``collection_actions`` -- what a human actually approved.

A recommendation is a proposal; a collection action is a decision a person made
about it. Phase 4 reaches ``APPROVED`` and stops there. Phase 5 owns sending,
which is why ``message_id`` is declared but has no foreign key yet -- the
``messages`` table does not exist, and a column pointing at nothing is honest
about that while a fabricated table would not be.

**``edited_subject`` / ``edited_body`` are the record of what was signed off.**
When Phase 5's send path runs, it reads *these*, falling back to the
recommendation's draft only when the human made no edit. Reading the AI draft
directly would let a retry silently discard a correction someone made by hand --
which is the difference between a resend and sending the wrong thing twice.

**``idempotency_key`` is unique per organization.** Approval is the moment a
message becomes real, so a double-clicked Approve button must not create two.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from chase.db.base import Base, OrganizationScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin
from chase.models.enums import Action, CollectionActionStatus, pg_enum


class CollectionAction(Base, UUIDPrimaryKeyMixin, OrganizationScopedMixin, TimestampMixin):
    __tablename__ = "collection_actions"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_collection_actions_organization_id_idempotency_key",
        ),
        Index(
            "ix_collection_actions_organization_status_created",
            "organization_id",
            "status",
            text("created_at DESC"),
        ),
        Index(
            "ix_collection_actions_organization_invoice",
            "organization_id",
            "invoice_id",
        ),
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False
    )
    #: Nullable so a manually initiated action has somewhere to live later; in
    #: Phase 4 every action originates from a recommendation.
    recommendation_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("ai_recommendations.id", ondelete="SET NULL"),
        nullable=True,
    )

    action_type: Mapped[Action] = mapped_column(
        pg_enum(Action, "collection_action"), nullable=False
    )
    status: Mapped[CollectionActionStatus] = mapped_column(
        pg_enum(CollectionActionStatus, "collection_action_status"),
        nullable=False,
        server_default=text("'PENDING'"),
    )

    # -- the human ----------------------------------------------------------
    #: NOT NULL the moment status reaches APPROVED, enforced by the service
    #: rather than the column, because PENDING rows legitimately have no
    #: approver yet.
    approved_by_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    edited_subject: Mapped[str | None] = mapped_column(Text(), nullable=True)
    edited_body: Mapped[str | None] = mapped_column(Text(), nullable=True)

    # -- execution (Phase 5) -------------------------------------------------
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: No FK: ``messages`` arrives in Phase 5. The column is here so approval
    #: records need no schema change when sending ships.
    message_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text(), nullable=True)

    idempotency_key: Mapped[str] = mapped_column(Text(), nullable=False)
