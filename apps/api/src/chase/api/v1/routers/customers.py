"""``/api/v1/customers`` -- who owes money, and who is slow about it.

Read-only. ``PATCH /{id}`` from the original API sketch is deliberately absent:
an email override needs a column to hold it, because writing to
``customers.email`` would be destroyed by the next sync, which overwrites
provider fields. Adding one is schema work for a capability nothing in Phase 3
needs.

Sorting note: the behavioural columns are ``NULL`` for most customers on a real
ledger, and ``core.pagination.order_by`` puts nulls last in both directions.
PostgreSQL's default -- nulls first on ``DESC`` -- would present "we do not know"
at the top of "worst payers first", which is a different and false claim.
"""

from __future__ import annotations

import uuid
from datetime import datetime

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
from chase.models.customer import Customer
from chase.repositories.customers import CUSTOMER_SORTS, CustomerRepository
from chase.repositories.invoices import INVOICE_SORTS, InvoiceRepository
from chase.schemas.base import ErrorResponse
from chase.schemas.receivables import (
    CustomerDetailResponse,
    CustomerListResponse,
    CustomerPositionResponse,
    CustomerResponse,
    CustomerStatisticsResponse,
    InvoiceListResponse,
    PaymentListResponse,
    PaymentResponse,
)
from chase.services.receivables import is_newly_seen

from .invoices import invoice_response

router = APIRouter(prefix="/customers", tags=["customers"])


def customer_response(
    customer: Customer, totals_currency: str, *, now: datetime
) -> CustomerResponse:
    return CustomerResponse(
        id=customer.id,
        name=customer.name,
        company_name=customer.company_name,
        email=customer.email,
        phone=customer.phone,
        invoice_count=customer.invoice_count,
        paid_invoice_count=customer.paid_invoice_count,
        total_invoiced=customer.total_invoiced,
        total_outstanding=customer.total_outstanding,
        # Cached money columns are single-valued and cannot represent a
        # multi-currency customer (decision D1). Saying which currency they are
        # in is what stops a client reading a subset as the whole.
        totals_currency=totals_currency,
        relationship_value=customer.relationship_value,
        average_payment_delay_days=customer.average_payment_delay_days,
        payment_delay_stddev_days=customer.payment_delay_stddev_days,
        payment_reliability_score=customer.payment_reliability_score,
        last_payment_at=customer.last_payment_at,
        metrics_computed_at=customer.metrics_computed_at,
        first_seen_at=customer.first_seen_at,
        # Derived per request rather than stored: the badge then lapses on its
        # own after 24 hours, with no sweep job and no second write.
        is_new=is_newly_seen(customer.first_seen_at, now),
        customer_since=customer.provider_created_at,
    )


@router.get(
    "",
    response_model=CustomerListResponse,
    responses={
        400: {"model": ErrorResponse},
        401: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
    summary="Customers, with their cached behavioural metrics",
)
async def list_customers(
    actor: RequireMember,
    session: SessionDep,
    receivables: ReceivablesDep,
    settings: SettingsDep,
    search: str | None = Query(default=None, max_length=128),
    sort: str = Query(default="-total_outstanding"),
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None),
) -> CustomerListResponse:
    if sort not in CUSTOMER_SORTS:
        raise BadRequestError(f"Unknown sort. Use one of: {', '.join(CUSTOMER_SORTS)}.")

    secret = settings.app_secret.get_secret_value()
    decoded = decode_cursor(cursor, secret, expected_sort=sort) if cursor else None

    rows, has_more = await CustomerRepository(session).list_page(
        actor.require_organization_id, search=search, sort=sort, limit=limit, cursor=decoded
    )

    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        column_name, _direction = CUSTOMER_SORTS[sort]
        next_cursor = encode_cursor(
            Cursor(sort=sort, key=cursor_key(getattr(last, column_name)), id=last.id), secret
        )

    return CustomerListResponse(
        data=[
            customer_response(row, receivables.organization_currency, now=utc_now()) for row in rows
        ],
        next_cursor=next_cursor,
    )


@router.get(
    "/{customer_id}",
    response_model=CustomerDetailResponse,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    summary="One customer, with metrics and a live money position",
)
async def get_customer(
    customer_id: uuid.UUID,
    actor: RequireMember,
    session: SessionDep,
    receivables: ReceivablesDep,
    _: None = Depends(enforce_api_rate_limit),
) -> CustomerDetailResponse:
    organization_id = actor.require_organization_id
    repository = CustomerRepository(session)

    customer = await repository.get(organization_id, customer_id)
    if customer is None:
        raise NotFoundError("That customer could not be found.")

    # Live from invoice rows, not from the cache: what someone owes must not be
    # able to go stale behind a failed recompute.
    position = await repository.position(organization_id, customer_id, today=receivables.today)
    stats = await repository.statistics(organization_id, customer_id, today=receivables.today)

    base = customer_response(customer, receivables.organization_currency, now=utc_now())
    return CustomerDetailResponse(
        **base.model_dump(),
        position=[
            CustomerPositionResponse(
                currency=row.currency,
                outstanding=row.outstanding,
                overdue=row.overdue,
                open_count=row.open_count,
                overdue_count=row.overdue_count,
            )
            for row in position
        ],
        statistics=CustomerStatisticsResponse(
            total_invoices=stats.total_invoices,
            paid_invoices=stats.paid_invoices,
            partially_paid_invoices=stats.partially_paid_invoices,
            open_invoices=stats.open_invoices,
            overdue_invoices=stats.overdue_invoices,
            first_invoice_date=stats.first_invoice_date,
            last_invoice_date=stats.last_invoice_date,
        ),
    )


@router.get(
    "/{customer_id}/invoices",
    response_model=InvoiceListResponse,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    summary="One customer's invoices",
)
async def get_customer_invoices(
    customer_id: uuid.UUID,
    actor: RequireMember,
    session: SessionDep,
    receivables: ReceivablesDep,
    settings: SettingsDep,
    sort: str = Query(default="due_date"),
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None),
) -> InvoiceListResponse:
    if sort not in INVOICE_SORTS:
        raise BadRequestError(f"Unknown sort. Use one of: {', '.join(INVOICE_SORTS)}.")

    organization_id = actor.require_organization_id
    if not await CustomerRepository(session).exists(organization_id, customer_id):
        raise NotFoundError("That customer could not be found.")

    secret = settings.app_secret.get_secret_value()
    decoded = decode_cursor(cursor, secret, expected_sort=sort) if cursor else None

    rows, has_more = await InvoiceRepository(session).list_page(
        organization_id,
        today=receivables.today,
        due_soon_days=receivables.due_soon_days,
        customer_id=customer_id,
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
    "/{customer_id}/payments",
    response_model=PaymentListResponse,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    summary="One customer's payments, including unapplied ones",
)
async def get_customer_payments(
    customer_id: uuid.UUID,
    actor: RequireMember,
    session: SessionDep,
    settings: SettingsDep,
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None),
) -> PaymentListResponse:
    organization_id = actor.require_organization_id
    repository = CustomerRepository(session)
    if not await repository.exists(organization_id, customer_id):
        raise NotFoundError("That customer could not be found.")

    secret = settings.app_secret.get_secret_value()
    decoded = decode_cursor(cursor, secret, expected_sort="paid_at") if cursor else None

    rows, has_more = await repository.payments_page(
        organization_id, customer_id, limit=limit, cursor=decoded
    )

    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        next_cursor = encode_cursor(
            Cursor(sort="paid_at", key=cursor_key(last.paid_at), id=last.id), secret
        )

    return PaymentListResponse(
        data=[
            PaymentResponse(
                id=payment.id,
                amount=payment.amount,
                currency=payment.currency,
                paid_at=payment.paid_at,
                invoice_id=payment.invoice_id,
                invoice_number=payment.invoice.invoice_number if payment.invoice else None,
            )
            for payment in rows
        ],
        next_cursor=next_cursor,
    )


__all__ = ["router"]
