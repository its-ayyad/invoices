"""``ai_usage_events`` -- one row per provider call, per organization.

This is what makes the monthly token budget enforceable rather than aspirational.
The budget is **not a billing control** -- during development the marginal cost
is zero and it still applies. It is a blast-radius control: an accidental
regeneration loop burns free quota and hammers a third party exactly as it would
burn a card, and both should stop at a known ceiling (plan 8, A19).

A row is written for **every** call, including a failed one. A call that timed
out still consumed quota at the provider and still represents work the system
attempted, so a ledger that recorded only successes would under-count precisely
during the incident it exists to bound.

``billing_period`` is the ``YYYY-MM`` the call belongs to in UTC, stored rather
than derived so the budget query is an index seek on a text equality instead of
a date-function scan over the whole table.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from chase.db.base import Base, OrganizationScopedMixin, UUIDPrimaryKeyMixin


class AIUsageEvent(Base, UUIDPrimaryKeyMixin, OrganizationScopedMixin):
    """No ``updated_at``: a usage record is a fact about a past call.

    Rewriting one would mean the ledger disagrees with what happened, so the
    table carries ``created_at`` only and is never updated.
    """

    __tablename__ = "ai_usage_events"
    __table_args__ = (
        # The budget query: sum tokens for one org in one period.
        Index(
            "ix_ai_usage_events_organization_period",
            "organization_id",
            "billing_period",
        ),
        # The rate-limit query and the operational timeline.
        Index(
            "ix_ai_usage_events_organization_created",
            "organization_id",
            text("created_at DESC"),
        ),
    )

    #: ``YYYY-MM`` in UTC. See the module docstring for why it is stored.
    billing_period: Mapped[str] = mapped_column(Text(), nullable=False)
    #: ``recommendation`` or ``message`` -- which call this was.
    operation: Mapped[str] = mapped_column(Text(), nullable=False)
    provider: Mapped[str] = mapped_column(Text(), nullable=False)
    model: Mapped[str] = mapped_column(Text(), nullable=False)
    prompt_version: Mapped[str] = mapped_column(Text(), nullable=False)

    input_tokens: Mapped[int] = mapped_column(Integer(), nullable=False, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(Integer(), nullable=False, server_default=text("0"))
    latency_ms: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)

    succeeded: Mapped[bool] = mapped_column(Boolean(), nullable=False)
    #: The exception class name, never the message -- a provider error string can
    #: echo request content back, and this table is read in support contexts.
    error_type: Mapped[str | None] = mapped_column(Text(), nullable=True)

    #: Nullable: a call that failed before persistence has no recommendation.
    recommendation_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("ai_recommendations.id", ondelete="SET NULL"),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
