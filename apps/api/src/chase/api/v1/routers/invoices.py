"""``/api/v1/invoices`` -- the ledger, read-only.

**Every route here is a GET, and that is the enforcement of invariant I1.** There
is no route that writes ``amount``, ``balance``, or ``status``, so no guard is
needed inside one: the provider is the only source of truth for money, and the
absence of the route is what makes that true rather than aspirational (API 3).

Route order matters. ``/summary`` and ``/aging`` are declared **before**
``/{invoice_id}``: FastAPI matches in registration order, so the parameterised
route would otherwise swallow "summary" and reject it as a malformed UUID. Phase
2 hit exactly this with ``/sync/history``.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, Query

from chase.api.v1.deps import (
    ReceivablesDep,
    RequireMember,
    SessionDep,
    SettingsDep,
    enforce_api_rate_limit,
)
from chase.core.clock import utc_now
from chase.core.errors import BadRequestError, NotFoundError
from chase.core.pagination import Cursor, cursor_key, decode_cursor, encode_cursor
from chase.models.enums import AccountingProviderName
from chase.models.invoice import Invoice
from chase.repositories.accounting_connections import AccountingConnectionRepository
from chase.repositories.customers import CustomerRepository
from chase.repositories.invoices import (
    AGING_BUCKETS,
    INVOICE_SORTS,
    InvoiceRepository,
)
from chase.schemas.base import ErrorResponse
from chase.schemas.receivables import (
    AgingBucketResponse,
    AgingListResponse,
    AgingResponse,
    CustomerBriefResponse,
    InvoiceDetailResponse,
    InvoiceListResponse,
    InvoiceResponse,
    PaymentResponse,
    ReceivablesSummaryResponse,
    SummaryResponse,
)
from chase.services.receivables import ReceivablesService, is_newly_seen

router = APIRouter(prefix="/invoices", tags=["invoices"])

STATUS_FILTERS = ("all", "open", "overdue", "due_soon", "paid", "no_due_date")


def invoice_response(invoice: Invoice, receivables: ReceivablesService) -> InvoiceResponse:
    """Build the wire shape, deriving lateness once, server-side.

    The client never re-derives it from dates: two clients deriving the same
    predicate independently is how a web app and a later mobile app end up
    disagreeing about which invoices are late.
    """
    customer = invoice.customer
    return InvoiceResponse(
        id=invoice.id,
        invoice_number=invoice.invoice_number,
        amount=invoice.amount,
        balance=invoice.balance,
        currency=invoice.currency,
        issue_date=invoice.issue_date,
        due_date=invoice.due_date,
        status=invoice.status,
        days_overdue=receivables.days_overdue(invoice),
        collection_state=receivables.collection_state(invoice),
        customer=CustomerBriefResponse(
            id=customer.id,
            name=customer.name,
            company_name=customer.company_name,
            email=customer.email,
            payment_reliability_score=customer.payment_reliability_score,
            metrics_computed_at=customer.metrics_computed_at,
            is_new=is_newly_seen(customer.first_seen_at, utc_now()),
        ),
        last_synced_at=invoice.last_synced_at,
    )


@router.get(
    "/summary",
    response_model=SummaryResponse,
    responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="Receivables totals, per currency",
)
async def get_summary(
    actor: RequireMember,
    session: SessionDep,
    receivables: ReceivablesDep,
    _: None = Depends(enforce_api_rate_limit),
) -> SummaryResponse:
    organization_id = actor.require_organization_id
    rows = await InvoiceRepository(session).summary(
        organization_id, today=receivables.today, due_soon_days=receivables.due_soon_days
    )

    connection = await AccountingConnectionRepository(session).get_live(
        organization_id, AccountingProviderName.QUICKBOOKS
    )

    return SummaryResponse(
        currencies=[
            ReceivablesSummaryResponse(
                currency=row.currency,
                outstanding=row.outstanding,
                overdue=row.overdue,
                due_soon=row.due_soon,
                not_yet_due=row.not_yet_due,
                no_due_date=row.no_due_date,
                open_count=row.open_count,
                overdue_count=row.overdue_count,
                due_soon_count=row.due_soon_count,
                no_due_date_count=row.no_due_date_count,
            )
            for row in rows
        ],
        organization_currency=receivables.organization_currency,
        due_soon_days=receivables.due_soon_days,
        as_of=receivables.today,
        # Every figure above is as of a sync. Presenting money without its
        # as-of time is what people make decisions on and later regret.
        last_synced_at=connection.last_synced_at if connection else None,
    )


@router.get(
    "/aging",
    response_model=AgingListResponse,
    responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="Overdue balance split by age, per currency",
)
async def get_aging(
    actor: RequireMember,
    session: SessionDep,
    receivables: ReceivablesDep,
    _: None = Depends(enforce_api_rate_limit),
) -> AgingListResponse:
    profiles = await InvoiceRepository(session).aging(
        actor.require_organization_id, today=receivables.today
    )
    order = [key for key, _low, _high in AGING_BUCKETS] + ["no_due_date"]
    return AgingListResponse(
        currencies=[
            AgingResponse(
                currency=profile.currency,
                buckets=[
                    AgingBucketResponse(
                        bucket=key,
                        amount=profile.buckets[key][0],
                        count=profile.buckets[key][1],
                    )
                    for key in order
                ],
            )
            for profile in profiles
        ],
        as_of=receivables.today,
    )


@router.get(
    "",
    response_model=InvoiceListResponse,
    responses={
        400: {"model": ErrorResponse},
        401: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
    summary="Invoices, filtered and sorted",
)
async def list_invoices(
    actor: RequireMember,
    session: SessionDep,
    receivables: ReceivablesDep,
    settings: SettingsDep,
    status: str = Query(default="all"),
    customer_id: uuid.UUID | None = Query(default=None),
    search: str | None = Query(default=None, max_length=128),
    min_amount: Decimal | None = Query(default=None, ge=0),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    sort: str = Query(default="due_date"),
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None),
) -> InvoiceListResponse:
    if status not in STATUS_FILTERS:
        raise BadRequestError(f"Unknown status filter. Use one of: {', '.join(STATUS_FILTERS)}.")
    if sort not in INVOICE_SORTS:
        raise BadRequestError(f"Unknown sort. Use one of: {', '.join(INVOICE_SORTS)}.")

    organization_id = actor.require_organization_id
    if customer_id is not None and not await CustomerRepository(session).exists(
        organization_id, customer_id
    ):
        # 404 rather than 403: a 403 would confirm the id exists in some other
        # organization and turn UUIDs into an enumeration oracle.
        raise NotFoundError("That customer could not be found.")

    secret = settings.app_secret.get_secret_value()
    decoded = decode_cursor(cursor, secret, expected_sort=sort) if cursor else None

    rows, has_more = await InvoiceRepository(session).list_page(
        organization_id,
        today=receivables.today,
        due_soon_days=receivables.due_soon_days,
        status=status,  # type: ignore[arg-type]
        customer_id=customer_id,
        search=search,
        min_amount=min_amount,
        currency=currency.upper() if currency else None,
        sort=sort,
        limit=limit,
        cursor=decoded,
    )

    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        column_name, _direction = INVOICE_SORTS[sort]
        next_cursor = encode_cursor(
            Cursor(sort=sort, key=cursor_key(getattr(last, column_name)), id=last.id), secret
        )

    return InvoiceListResponse(
        data=[invoice_response(row, receivables) for row in rows], next_cursor=next_cursor
    )


@router.get(
    "/{invoice_id}",
    response_model=InvoiceDetailResponse,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    summary="One invoice, with its customer and payments",
)
async def get_invoice(
    invoice_id: uuid.UUID,
    actor: RequireMember,
    session: SessionDep,
    receivables: ReceivablesDep,
    _: None = Depends(enforce_api_rate_limit),
) -> InvoiceDetailResponse:
    invoice = await InvoiceRepository(session).get(actor.require_organization_id, invoice_id)
    if invoice is None:
        # Covers "never existed" and "the provider deleted it" identically. A
        # soft-deleted invoice is invisible here by design.
        raise NotFoundError("That invoice could not be found.")

    base = invoice_response(invoice, receivables)
    return InvoiceDetailResponse(
        **base.model_dump(),
        amount_paid=receivables.amount_paid(invoice),
        payment_link=invoice.payment_link,
        payments=[
            PaymentResponse(
                id=payment.id,
                amount=payment.amount,
                currency=payment.currency,
                paid_at=payment.paid_at,
                invoice_id=payment.invoice_id,
                invoice_number=invoice.invoice_number,
            )
            for payment in invoice.payments
            if payment.deleted_at is None
        ],
    )


__all__ = ["router"]
