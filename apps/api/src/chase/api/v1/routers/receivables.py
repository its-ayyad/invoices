"""``/api/v1/receivables`` -- the Needs Attention feed.

A **ranking**, not a filtered view of the ledger, which is why it is not under
``/invoices``. Phase 4 replaces the ranker with the AI decision engine; keeping
it behind its own route means that swap changes the ordering without changing
the shape any client depends on.

There is no AI here, no model call, and no stored recommendation. The ranking is
``balance x age_weight`` over stored columns, and each row's reason travels as
**structured data** so the client composes the sentence -- assembling prose here
would freeze the phrasing into the API and put presentation in the wrong layer.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from chase.api.v1.deps import (
    ReceivablesDep,
    RequireMember,
    SessionDep,
    SettingsDep,
    enforce_api_rate_limit,
)
from chase.repositories.invoices import InvoiceRepository
from chase.schemas.base import ErrorResponse
from chase.schemas.receivables import (
    AttentionItemResponse,
    AttentionReasonResponse,
    AttentionResponse,
)

from .invoices import invoice_response

router = APIRouter(prefix="/receivables", tags=["receivables"])


@router.get(
    "/attention",
    response_model=AttentionResponse,
    responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="Invoices needing collection action, ranked by exposure",
)
async def get_attention(
    actor: RequireMember,
    session: SessionDep,
    receivables: ReceivablesDep,
    settings: SettingsDep,
    limit: int = Query(default=10, ge=1, le=50),
    _: None = Depends(enforce_api_rate_limit),
) -> AttentionResponse:
    rows = await InvoiceRepository(session).attention(
        actor.require_organization_id,
        today=receivables.today,
        # An invoice with no due date is not overdue, but it is still unpaid
        # money. It becomes eligible only once it has aged past this window
        # since issue, so it stays visible without being labelled late.
        no_due_date_age_days=settings.collection_no_due_date_age_days,
        limit=limit,
    )

    return AttentionResponse(
        data=[
            AttentionItemResponse(
                invoice=invoice_response(row.invoice, receivables),
                reason=AttentionReasonResponse(
                    days_overdue=row.days_overdue,
                    balance=row.invoice.balance,
                    currency=row.invoice.currency,
                ),
            )
            for row in rows
        ],
        as_of=receivables.today,
    )


__all__ = ["router"]
