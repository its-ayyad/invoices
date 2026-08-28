"""Response models for invoices, customers, and the receivables aggregates.

Two conventions carry the weight here.

**Money is a decimal string, never a JSON number.** JSON numbers are IEEE 754
doubles, and a large invoice would be silently misrepresented on the way out.
Every amount travels as a string beside its own currency code.

**Every field is listed explicitly.** No ``from_attributes`` sweep over an ORM
object, so a column added in a later phase cannot leak into a response by
accident (SECURITY 5).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import PlainSerializer

from chase.models.enums import InvoiceStatus
from chase.schemas.base import ResponseModel

#: Serialised as a string, always. `Decimal` would otherwise render as a JSON
#: number and lose precision in any client that parses it as a double.
Money = Annotated[Decimal, PlainSerializer(lambda v: f"{v:f}", return_type=str)]


class CurrencyAmountResponse(ResponseModel):
    currency: str
    amount: Money


class ReceivablesSummaryResponse(ResponseModel):
    """One currency's figures.

    Never a cross-currency total: adding 1,000 USD to 1,000 EUR produces 2,000
    of nothing, and converting would require an exchange rate we have no source
    or policy for.
    """

    currency: str
    outstanding: Money
    overdue: Money
    due_soon: Money
    not_yet_due: Money
    no_due_date: Money
    open_count: int
    overdue_count: int
    due_soon_count: int
    no_due_date_count: int


class SummaryResponse(ResponseModel):
    """The dashboard headline.

    `recovered_this_month`, `actions_pending`, and `time_saved_minutes` were in
    the original API sketch and are deliberately absent: all three need Phase
    4/5 tables, and returning `0` would assert "you recovered nothing", which is
    a different and false statement from "we cannot know yet".
    """

    currencies: list[ReceivablesSummaryResponse]
    organization_currency: str
    due_soon_days: int
    as_of: date
    last_synced_at: datetime | None


class AgingBucketResponse(ResponseModel):
    bucket: str
    amount: Money
    count: int


class AgingResponse(ResponseModel):
    currency: str
    buckets: list[AgingBucketResponse]


class AgingListResponse(ResponseModel):
    currencies: list[AgingResponse]
    as_of: date


class CustomerBriefResponse(ResponseModel):
    """The customer as it appears beside an invoice."""

    id: uuid.UUID
    name: str
    company_name: str | None
    email: str | None
    #: Newly discovered by Chase within the last 24 hours. Computed per request
    #: from `first_seen_at`, so it lapses on its own with no job and no write.
    is_new: bool = False
    #: `null` below three completed invoices -- "not enough history", never a
    #: fabricated score (AI.md 2.1).
    payment_reliability_score: int | None
    metrics_computed_at: datetime | None


class InvoiceResponse(ResponseModel):
    id: uuid.UUID
    invoice_number: str | None
    amount: Money
    balance: Money
    currency: str
    issue_date: date | None
    #: Nullable, and rendered as "no due date on record" -- never coerced.
    due_date: date | None
    status: InvoiceStatus
    #: `null` when `due_date` is `null`. **Never 0**: `null` means "no due date
    #: on record", `0` means "due today".
    days_overdue: int | None
    collection_state: str
    customer: CustomerBriefResponse
    last_synced_at: datetime | None


class PaymentResponse(ResponseModel):
    id: uuid.UUID
    amount: Money
    currency: str
    paid_at: datetime | None
    invoice_id: uuid.UUID | None
    invoice_number: str | None


class InvoiceDetailResponse(InvoiceResponse):
    #: Sum of this invoice's allocations. **Display only** -- never the source of
    #: `balance`, which the provider alone owns (invariant I1).
    amount_paid: Money
    payment_link: str | None
    payments: list[PaymentResponse]


class InvoiceListResponse(ResponseModel):
    data: list[InvoiceResponse]
    next_cursor: str | None


class CustomerPositionResponse(ResponseModel):
    currency: str
    outstanding: Money
    overdue: Money
    open_count: int
    overdue_count: int


class CustomerResponse(ResponseModel):
    id: uuid.UUID
    name: str
    company_name: str | None
    email: str | None
    phone: str | None

    invoice_count: int
    paid_invoice_count: int
    #: Cached money columns are single-valued and therefore **organization
    #: currency only** (decision D1). `totals_currency` says which, so no client
    #: mistakes a subset for the whole.
    total_invoiced: Money
    total_outstanding: Money
    totals_currency: str
    relationship_value: Money | None

    #: All three are `null` together below three completed invoices.
    average_payment_delay_days: Money | None
    payment_delay_stddev_days: Money | None
    payment_reliability_score: int | None

    last_payment_at: datetime | None
    metrics_computed_at: datetime | None

    #: **When Chase first observed this customer.** `null` for everyone imported
    #: in the initial full sync -- the baseline -- and for rows synced before the
    #: field existed.
    first_seen_at: datetime | None
    #: Newly discovered within the last 24 hours of `first_seen_at`.
    is_new: bool
    #: QuickBooks' own `MetaData.CreateTime` -- the authoritative "customer
    #: since". `null` when the provider did not supply one. Never our clock.
    customer_since: datetime | None


class CustomerStatisticsResponse(ResponseModel):
    """The shape of a customer's invoice history. Counts, not money."""

    total_invoices: int
    paid_invoices: int
    partially_paid_invoices: int
    open_invoices: int
    overdue_invoices: int
    #: Earliest invoice issue date on record; `null` when there are none.
    first_invoice_date: date | None
    last_invoice_date: date | None


class CustomerDetailResponse(CustomerResponse):
    #: Live, per currency, from invoice rows -- not from the cache above.
    position: list[CustomerPositionResponse]
    statistics: CustomerStatisticsResponse


class CustomerListResponse(ResponseModel):
    data: list[CustomerResponse]
    next_cursor: str | None


class PaymentListResponse(ResponseModel):
    data: list[PaymentResponse]
    next_cursor: str | None


class AttentionReasonResponse(ResponseModel):
    """Structured, never prose.

    The client composes the sentence. Assembling it here would freeze the
    phrasing into the API and put presentation in the wrong layer -- and Phase 4
    replaces the ranking behind this without changing the shape.
    """

    days_overdue: int | None
    balance: Money
    currency: str


class AttentionItemResponse(ResponseModel):
    invoice: InvoiceResponse
    reason: AttentionReasonResponse


class AttentionResponse(ResponseModel):
    data: list[AttentionItemResponse]
    as_of: date
