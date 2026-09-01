"""``/api/v1/recommendations`` -- the Action Center, and the approval it gates.

**Every route here is a read, or a write to Chase's own tables.** None of them
calls a model. Generation is a background task, and this is deliberate on two
counts: page load must not depend on a third party's latency, and a user holding
down refresh must not be able to spend an organization's whole budget.

The one route that can cause a model call is ``POST /{id}/regenerate``, and it
does so by **enqueuing** -- it returns immediately, the work happens in a worker,
and it is subject to the same budget and rate ceilings as every other path. A
ceiling a user can click past is not a ceiling.

**Approval is where a proposal becomes a decision.** It writes a
``collection_actions`` row carrying the text the human actually signed off on,
records who approved it, and stops. Phase 5 reads that row and sends. Nothing
here sends anything, and ``FEATURE_AUTO_SEND`` is false in every environment.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from chase.api.v1.deps import (
    AuditServiceDep,
    ReceivablesDep,
    RequireMember,
    SessionDep,
    SettingsDep,
    enforce_api_rate_limit,
)
from chase.core.ids import new_id
from chase.models.ai_recommendation import AIRecommendation
from chase.models.collection_action import CollectionAction
from chase.models.customer import Customer
from chase.models.enums import (
    SENDING_ACTIONS,
    CollectionActionStatus,
    ReasonCode,
    RecommendationStatus,
)
from chase.models.invoice import Invoice
from chase.schemas.base import ErrorResponse
from chase.schemas.recommendations import (
    ApproveRecommendationRequest,
    CollectionActionResponse,
    RecommendationDraftResponse,
    RecommendationEvidenceResponse,
    RecommendationListResponse,
    RecommendationResponse,
)

from .invoices import invoice_response

router = APIRouter(prefix="/recommendations", tags=["recommendations"])

#: Statuses a user can move a live recommendation into from the Action Center.
#: ``APPROVED`` is deliberately absent -- it is reached only through the approve
#: route, which also writes the collection action.
_RESOLVABLE = {RecommendationStatus.SKIPPED, RecommendationStatus.DISMISSED}


@router.get(
    "",
    response_model=RecommendationListResponse,
    responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="Pending recommendations, newest first",
)
async def list_recommendations(
    actor: RequireMember,
    session: SessionDep,
    settings: SettingsDep,
    receivables: ReceivablesDep,
    limit: int = Query(default=25, ge=1, le=100),
    _: None = Depends(enforce_api_rate_limit),
) -> RecommendationListResponse:
    """A read. No generation happens here, whatever the feed looks like."""
    organization_id = actor.require_organization_id

    rows = (
        (
            await session.execute(
                select(AIRecommendation, Customer, Invoice)
                .join(Customer, Customer.id == AIRecommendation.customer_id)
                .join(Invoice, Invoice.id == AIRecommendation.invoice_id)
                .where(
                    AIRecommendation.organization_id == organization_id,
                    AIRecommendation.status == RecommendationStatus.PENDING_REVIEW,
                )
                .order_by(AIRecommendation.created_at.desc())
                .limit(limit)
            )
        )
        .tuples()
        .all()
    )

    data = [
        _to_response(recommendation, customer, invoice_response(invoice, receivables))
        for recommendation, customer, invoice in rows
    ]

    return RecommendationListResponse(
        data=data,
        # Surfaced rather than inferred: the user is told when the feed is
        # deterministic because a ceiling was hit, not left to guess.
        budget_exhausted=any(
            ReasonCode.BUDGET_EXHAUSTED.value in item.reason_codes for item in data
        ),
        ai_enabled=settings.ai_active,
        ai_disabled_reason=settings.ai_disabled_reason,
    )


@router.get(
    "/{recommendation_id}",
    response_model=RecommendationResponse,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    summary="One recommendation, with its evidence",
)
async def get_recommendation(
    recommendation_id: uuid.UUID,
    actor: RequireMember,
    session: SessionDep,
    receivables: ReceivablesDep,
    _: None = Depends(enforce_api_rate_limit),
) -> RecommendationResponse:
    recommendation, customer, invoice = await _load(
        session, actor.require_organization_id, recommendation_id
    )
    return _to_response(recommendation, customer, invoice_response(invoice, receivables))


@router.post(
    "/{recommendation_id}/approve",
    response_model=CollectionActionResponse,
    status_code=status.HTTP_201_CREATED,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    summary="Approve a recommendation, recording what the human signed off on",
)
async def approve_recommendation(
    recommendation_id: uuid.UUID,
    payload: ApproveRecommendationRequest,
    actor: RequireMember,
    session: SessionDep,
    audit: AuditServiceDep,
    _: None = Depends(enforce_api_rate_limit),
) -> CollectionActionResponse:
    """Turn a proposal into a decision. **Nothing is sent.**

    The approved text is written to ``collection_actions``, not back onto the
    recommendation: the record of what a person approved has to survive
    independently of what the model proposed, or a retry could re-read the
    original and discard an edit someone made by hand.
    """
    organization_id = actor.require_organization_id
    recommendation, _customer, _invoice = await _load(session, organization_id, recommendation_id)

    if recommendation.status is not RecommendationStatus.PENDING_REVIEW:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"recommendation is {recommendation.status.value}, not pending review",
        )

    action = CollectionAction(
        id=new_id(),
        organization_id=organization_id,
        invoice_id=recommendation.invoice_id,
        recommendation_id=recommendation.id,
        action_type=recommendation.action,
        status=CollectionActionStatus.APPROVED,
        approved_by_id=actor.require_user_id,
        approved_at=_utcnow(),
        edited_subject=payload.edited_subject
        or (recommendation.draft_subject if recommendation.action in SENDING_ACTIONS else None),
        edited_body=payload.edited_body
        or (recommendation.draft_body if recommendation.action in SENDING_ACTIONS else None),
        # Keyed on the recommendation, so a double-clicked Approve button
        # collides on the unique index rather than creating two decisions.
        idempotency_key=f"approve:{recommendation.id}",
    )
    session.add(action)

    await session.execute(
        update(AIRecommendation)
        .where(
            AIRecommendation.organization_id == organization_id,
            AIRecommendation.id == recommendation.id,
        )
        .values(
            status=RecommendationStatus.APPROVED,
            resolved_at=_utcnow(),
            resolved_by_id=actor.require_user_id,
        )
    )

    audit.record(
        actor,
        action="collection_action.approved",
        entity_type="collection_action",
        entity_id=action.id,
        metadata={
            "recommendation_id": str(recommendation.id),
            "invoice_id": str(recommendation.invoice_id),
            "action_type": recommendation.action.value,
            "edited": bool(payload.edited_subject or payload.edited_body),
            "source": recommendation.source.value,
            "guard_outcome": recommendation.guard_outcome.value,
        },
    )
    # The route owns the transaction boundary, as every write route here does:
    # the action row, the recommendation's new status, and the audit entry are
    # one decision and must land together or not at all.
    await session.commit()
    return _action_response(action)


@router.post(
    "/{recommendation_id}/skip",
    response_model=RecommendationResponse,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    summary="Skip this recommendation for now",
)
async def skip_recommendation(
    recommendation_id: uuid.UUID,
    actor: RequireMember,
    session: SessionDep,
    audit: AuditServiceDep,
    receivables: ReceivablesDep,
    _: None = Depends(enforce_api_rate_limit),
) -> RecommendationResponse:
    return await _resolve(
        session, audit, actor, recommendation_id, RecommendationStatus.SKIPPED, receivables
    )


@router.post(
    "/{recommendation_id}/dismiss",
    response_model=RecommendationResponse,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    summary="Dismiss this recommendation",
)
async def dismiss_recommendation(
    recommendation_id: uuid.UUID,
    actor: RequireMember,
    session: SessionDep,
    audit: AuditServiceDep,
    receivables: ReceivablesDep,
    _: None = Depends(enforce_api_rate_limit),
) -> RecommendationResponse:
    return await _resolve(
        session, audit, actor, recommendation_id, RecommendationStatus.DISMISSED, receivables
    )


@router.post(
    "/invoices/{invoice_id}/regenerate",
    status_code=status.HTTP_202_ACCEPTED,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    summary="Ask for a fresh recommendation for one invoice",
)
async def regenerate(
    invoice_id: uuid.UUID,
    actor: RequireMember,
    session: SessionDep,
    settings: SettingsDep,
    _: None = Depends(enforce_api_rate_limit),
) -> Response:
    """Enqueue. The request never waits on a model, and never bypasses a ceiling."""
    organization_id = actor.require_organization_id

    invoice = (
        await session.execute(
            select(Invoice.id).where(
                Invoice.organization_id == organization_id,
                Invoice.id == invoice_id,
                Invoice.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if invoice is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="invoice not found")

    if not settings.ai_active:
        # Honest rather than silently enqueuing work that will produce a
        # policy-only answer the user did not ask for.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=settings.ai_disabled_reason or "ai_disabled",
        )

    from chase.workers.recommendation_tasks import generate_recommendation

    generate_recommendation.delay(str(organization_id), str(invoice_id), force=True)
    return Response(status_code=status.HTTP_202_ACCEPTED)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _load(
    session: AsyncSession, organization_id: uuid.UUID, recommendation_id: uuid.UUID
) -> tuple[AIRecommendation, Customer, Invoice]:
    row = (
        (
            await session.execute(
                select(AIRecommendation, Customer, Invoice)
                .join(Customer, Customer.id == AIRecommendation.customer_id)
                .join(Invoice, Invoice.id == AIRecommendation.invoice_id)
                .options(selectinload(Invoice.customer))
                .where(
                    AIRecommendation.organization_id == organization_id,
                    AIRecommendation.id == recommendation_id,
                )
            )
        )
        .tuples()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="recommendation not found"
        )
    return row


async def _resolve(
    session: AsyncSession,
    audit: Any,
    actor: Any,
    recommendation_id: uuid.UUID,
    new_status: RecommendationStatus,
    receivables: Any,
) -> RecommendationResponse:
    organization_id = actor.require_organization_id
    recommendation, customer, invoice = await _load(session, organization_id, recommendation_id)

    if recommendation.status is not RecommendationStatus.PENDING_REVIEW:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"recommendation is {recommendation.status.value}, not pending review",
        )
    assert new_status in _RESOLVABLE

    recommendation.status = new_status
    recommendation.resolved_at = _utcnow()
    recommendation.resolved_by_id = actor.require_user_id

    audit.record(
        actor,
        action=f"recommendation.{new_status.value.lower()}",
        entity_type="ai_recommendation",
        entity_id=recommendation.id,
        metadata={"invoice_id": str(recommendation.invoice_id)},
    )
    await session.commit()
    return _to_response(recommendation, customer, invoice_response(invoice, receivables))


def _to_response(
    recommendation: AIRecommendation, customer: Customer, invoice: Any
) -> RecommendationResponse:
    facts = recommendation.facts or {}
    fact_invoice = facts.get("invoice", {})
    fact_customer = facts.get("customer", {})
    fact_history = facts.get("history", {})

    draft = None
    if recommendation.draft_subject and recommendation.draft_body:
        draft = RecommendationDraftResponse(
            subject=recommendation.draft_subject,
            body=recommendation.draft_body,
            guard_outcome=recommendation.guard_outcome,
            guard_violations=list(recommendation.guard_violations or []),
        )

    return RecommendationResponse(
        id=recommendation.id,
        invoice_id=recommendation.invoice_id,
        customer_id=recommendation.customer_id,
        customer_name=customer.company_name or customer.name,
        action=recommendation.action,
        urgency=recommendation.urgency,
        tone=recommendation.tone,
        confidence=float(recommendation.confidence),
        reason_codes=[ReasonCode(code) for code in recommendation.reason_codes],
        reason_summary=recommendation.reason_summary,
        recommended_send_at=recommendation.recommended_send_at,
        source=recommendation.source,
        status=recommendation.status,
        model=recommendation.model,
        prompt_version=recommendation.prompt_version,
        created_at=recommendation.created_at,
        evidence=RecommendationEvidenceResponse(
            # Read from the stored snapshot, not the live ledger: the decision
            # explains itself only against the facts it actually saw.
            days_overdue=fact_invoice.get("days_overdue"),
            balance=fact_invoice.get("balance"),
            currency=fact_invoice.get("currency"),
            previous_reminder_count=fact_history.get("previous_reminder_count"),
            average_payment_delay_days=fact_customer.get("average_payment_delay_days"),
            is_partially_paid=fact_invoice.get("is_partially_paid"),
            allowed_actions=list(recommendation.allowed_actions or []),
            applied_rules=list(recommendation.applied_rules or []),
            skipped_rules=list(recommendation.skipped_rules or []),
        ),
        draft=draft,
        invoice=invoice,
    )


def _action_response(action: CollectionAction) -> CollectionActionResponse:
    return CollectionActionResponse(
        id=action.id,
        invoice_id=action.invoice_id,
        recommendation_id=action.recommendation_id,
        action_type=action.action_type,
        status=action.status.value,
        approved_by_id=action.approved_by_id,
        approved_at=action.approved_at,
        edited_subject=action.edited_subject,
        edited_body=action.edited_body,
        created_at=action.created_at or _utcnow(),
    )


def _utcnow() -> Any:
    from chase.core.clock import utc_now

    return utc_now()
