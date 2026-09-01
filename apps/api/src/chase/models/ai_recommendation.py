"""``ai_recommendations`` -- one decision about one invoice, with its evidence.

A recommendation is only trustworthy if you can reconstruct *why* it was made
after the fact, so this table stores the decision **and its whole input**:
``facts`` is the exact deterministic blob the policy saw, ``allowed_actions`` is
what the policy permitted, ``fact_hash`` is what identifies that input, and
``prompt_version`` and ``model`` say what read it. A recommendation whose reason
cannot be reconstructed is a recommendation a user cannot audit.

**There is no amount, balance, or due date column here.** The financial facts
live in ``invoices``, and a recommendation *references* them via ``facts``
rather than restating them. A second copy of a balance is a second source of
truth about money (invariant I1).

**At most one live recommendation per invoice**, enforced by a partial unique
index on ``PENDING_REVIEW``. Generating a new one supersedes the old in the same
transaction. Without that constraint a retried worker silently doubles the
Action Center, which reads as the product malfunctioning rather than as a
duplicated job.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from chase.db.base import Base, OrganizationScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin
from chase.models.enums import (
    Action,
    GuardOutcome,
    OrgTone,
    RecommendationSource,
    RecommendationStatus,
    Urgency,
    pg_enum,
)


class AIRecommendation(Base, UUIDPrimaryKeyMixin, OrganizationScopedMixin, TimestampMixin):
    __tablename__ = "ai_recommendations"
    __table_args__ = (
        # At most one live recommendation per invoice. See the module docstring.
        Index(
            "uq_ai_recommendations_live_per_invoice",
            "organization_id",
            "invoice_id",
            unique=True,
            postgresql_where=text("status = 'PENDING_REVIEW'"),
        ),
        # The Action Center feed: newest pending first, within one org.
        Index(
            "ix_ai_recommendations_organization_status_created",
            "organization_id",
            "status",
            text("created_at DESC"),
        ),
        # Fact-hash gating: "has this exact input already been decided?"
        Index(
            "ix_ai_recommendations_organization_invoice_fact_hash",
            "organization_id",
            "invoice_id",
            "fact_hash",
        ),
        CheckConstraint(
            "confidence >= 0 AND confidence <= 1",
            name="confidence_range",
        ),
        # A recommendation with no justification is not explainable, and the
        # whole point of the table is that it is.
        CheckConstraint(
            "cardinality(reason_codes) > 0",
            name="reason_codes_not_empty",
        ),
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False
    )

    # -- the decision -------------------------------------------------------
    action: Mapped[Action] = mapped_column(pg_enum(Action, "collection_action"), nullable=False)
    urgency: Mapped[Urgency] = mapped_column(pg_enum(Urgency, "urgency"), nullable=False)
    #: Reuses ``org_tone`` rather than declaring a parallel vocabulary -- the
    #: organization's default tone and the recommended tone must be comparable.
    tone: Mapped[OrgTone] = mapped_column(pg_enum(OrgTone, "org_tone"), nullable=False)
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3), nullable=False)
    reason_codes: Mapped[list[str]] = mapped_column(ARRAY(Text()), nullable=False)
    reason_summary: Mapped[str] = mapped_column(Text(), nullable=False)
    #: Nullable: ``NO_ACTION`` has no send time, and inventing one would assert a
    #: plan that does not exist.
    recommended_send_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # -- provenance ---------------------------------------------------------
    source: Mapped[RecommendationSource] = mapped_column(
        pg_enum(RecommendationSource, "recommendation_source"), nullable=False
    )
    #: ``NULL`` for ``POLICY_ONLY`` -- no model ran, so naming one would be a lie.
    model: Mapped[str | None] = mapped_column(Text(), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(Text(), nullable=True)
    #: The exact deterministic input, as ``CollectionFacts.for_model`` renders it
    #: plus the identifiers that view omits. This is the evidence.
    facts: Mapped[dict[str, Any]] = mapped_column(nullable=False)
    fact_hash: Mapped[str] = mapped_column(Text(), nullable=False)
    #: What the policy permitted, stored so an after-the-fact reviewer can see
    #: the fence the model was choosing inside.
    allowed_actions: Mapped[list[str]] = mapped_column(ARRAY(Text()), nullable=False)
    #: Rules that ran and rules that were skipped for want of a fact, so
    #: "skipping is not passing" is visible rather than implied.
    applied_rules: Mapped[list[str]] = mapped_column(
        ARRAY(Text()), nullable=False, server_default=text("'{}'")
    )
    skipped_rules: Mapped[list[str]] = mapped_column(
        ARRAY(Text()), nullable=False, server_default=text("'{}'")
    )

    # -- the draft ----------------------------------------------------------
    #: Present only for a sending action, and only once a draft has been
    #: generated. ``guard_outcome`` says where the text actually came from -- no
    #: AI-generated text is ever displayed without it.
    draft_subject: Mapped[str | None] = mapped_column(Text(), nullable=True)
    draft_body: Mapped[str | None] = mapped_column(Text(), nullable=True)
    guard_outcome: Mapped[GuardOutcome] = mapped_column(
        pg_enum(GuardOutcome, "guard_outcome"),
        nullable=False,
        server_default=text("'NOT_APPLICABLE'"),
    )
    guard_violations: Mapped[list[str]] = mapped_column(
        ARRAY(Text()), nullable=False, server_default=text("'{}'")
    )

    # -- lifecycle ----------------------------------------------------------
    status: Mapped[RecommendationStatus] = mapped_column(
        pg_enum(RecommendationStatus, "recommendation_status"),
        nullable=False,
        server_default=text("'PENDING_REVIEW'"),
    )
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("ai_recommendations.id", ondelete="SET NULL"),
        nullable=True,
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
