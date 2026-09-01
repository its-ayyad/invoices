"""Response models for the Action Center.

Three conventions, and each is a safety property rather than a style choice.

**Provenance always travels with the text.** ``source`` and ``guard_outcome``
are required fields, not optional metadata: a user approving a deterministic
template while believing a model tailored it has been quietly misled, and the
only way to prevent that is to make the client unable to render the draft
without knowing where it came from.

**Reason codes travel as codes.** The API returns the enum, never a composed
sentence, so phrasing stays in the presentation layer where it can be changed
without an API version.

**Money is a decimal string.** Same rule as everywhere else in this codebase --
a JSON number is an IEEE 754 double, and a balance must not round on the way
out. The evidence block echoes the *stored* figures rather than recomputing
them, because the recommendation's whole claim is about what was true when it
was made.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from chase.models.enums import (
    Action,
    GuardOutcome,
    OrgTone,
    ReasonCode,
    RecommendationSource,
    RecommendationStatus,
    Urgency,
)
from chase.schemas.base import RequestModel, ResponseModel
from chase.schemas.receivables import InvoiceResponse, Money


class RecommendationEvidenceResponse(ResponseModel):
    """What the decision was made from -- the invoice's state at that moment.

    Deliberately a *snapshot*, read from the stored fact blob rather than from
    the live ledger. A recommendation explains itself only if it shows the
    facts it actually saw; showing today's figures beside yesterday's decision
    would make a correct decision look wrong.
    """

    days_overdue: int | None = None
    balance: Money | None = None
    currency: str | None = None
    previous_reminder_count: int | None = None
    average_payment_delay_days: float | None = None
    is_partially_paid: bool | None = None
    #: The fence the model chose inside, so the reviewer can see it.
    allowed_actions: list[Action] = Field(default_factory=list)
    applied_rules: list[str] = Field(default_factory=list)
    skipped_rules: list[str] = Field(default_factory=list)


class RecommendationDraftResponse(ResponseModel):
    """The message, and where its words came from.

    ``guard_outcome`` is required precisely so no client can render this
    without it.
    """

    subject: str
    body: str
    guard_outcome: GuardOutcome
    guard_violations: list[str] = Field(default_factory=list)


class RecommendationResponse(ResponseModel):
    id: uuid.UUID
    invoice_id: uuid.UUID
    customer_id: uuid.UUID
    customer_name: str

    action: Action
    urgency: Urgency
    tone: OrgTone
    confidence: float
    reason_codes: list[ReasonCode]
    reason_summary: str
    recommended_send_at: datetime | None = None

    #: `POLICY_ONLY` means no model was involved. The UI says so.
    source: RecommendationSource
    status: RecommendationStatus
    model: str | None = None
    prompt_version: str | None = None
    created_at: datetime

    evidence: RecommendationEvidenceResponse
    draft: RecommendationDraftResponse | None = None
    invoice: InvoiceResponse | None = None


class RecommendationListResponse(ResponseModel):
    data: list[RecommendationResponse]
    #: Present and true when this organization is over its AI budget, so the
    #: Action Center can say why its recommendations are deterministic instead
    #: of leaving the user to wonder.
    budget_exhausted: bool = False
    ai_enabled: bool = True
    ai_disabled_reason: str | None = None


class ApproveRecommendationRequest(RequestModel):
    """What the human signed off on.

    The edited text is stored on the ``collection_actions`` row rather than
    overwriting the draft, so the record of what a person approved survives
    independently of what the model proposed.
    """

    edited_subject: str | None = Field(default=None, max_length=120)
    edited_body: str | None = Field(default=None, max_length=2000)


class CollectionActionResponse(ResponseModel):
    id: uuid.UUID
    invoice_id: uuid.UUID
    recommendation_id: uuid.UUID | None
    action_type: Action
    status: str
    approved_by_id: uuid.UUID | None
    approved_at: datetime | None
    edited_subject: str | None
    edited_body: str | None
    created_at: datetime
