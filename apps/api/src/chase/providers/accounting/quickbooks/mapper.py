"""QuickBooks JSON in, canonical records out. **The only file that knows QBO's shape.**

Every field name Intuit uses appears here and nowhere else in the codebase.
`tools/lint_provider_imports.py` enforces that by forbidding imports of this
package from `services/`, `api/`, `policy/`, and `repositories/`.

Field mapping re-confirmed against the minorversion-75 reference on 2026-08-27.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from chase.core.logging import get_logger
from chase.models.enums import InvoiceStatus
from chase.providers.accounting.base import (
    ChangeNotification,
    CompanyInfo,
    RawCustomer,
    RawInvoice,
    RawPayment,
)

log = get_logger(__name__)


def _decimal(value: Any, default: str = "0") -> Decimal:
    """Money, never as float.

    QuickBooks returns amounts as JSON numbers, which Python parses to `float`.
    Going `float -> Decimal` directly preserves the binary rounding error
    (`Decimal(0.1)` is not `Decimal("0.1")`), so the value is stringified first.
    On a ledger those cents accumulate into a balance that does not reconcile.
    """
    if value is None:
        return Decimal(default)
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def _date(value: Any) -> date | None:
    """QuickBooks calendar fields are `YYYY-MM-DD`.

    Returns `None` rather than a sentinel: a missing due date is a real state
    that must stay distinguishable from a real date all the way to the UI.
    """
    if not value or not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _datetime(value: Any) -> datetime | None:
    """`MetaData.LastUpdatedTime`, ISO 8601 with an offset.

    Kept timezone-aware. A naive datetime here would blow up on comparison with
    the aware `provider_updated_at` column during the stale-write guard -- the
    one comparison that protects the ledger from out-of-order pages.
    """
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ---------------------------------------------------------------------------
# Customer
# ---------------------------------------------------------------------------


def map_customer(payload: dict[str, Any]) -> RawCustomer:
    email = (payload.get("PrimaryEmailAddr") or {}).get("Address")
    phone = (payload.get("PrimaryPhone") or {}).get("FreeFormNumber")

    # DisplayName is what the business calls this customer and is what a
    # reminder is addressed to. CompanyName is often blank for sole traders, so
    # falling back the other way round would produce empty-looking rows.
    name = _text(payload.get("DisplayName")) or _text(payload.get("CompanyName")) or "(unnamed)"

    return RawCustomer(
        external_id=str(payload["Id"]),
        name=name,
        company_name=_text(payload.get("CompanyName")),
        email=_text(email),
        phone=_text(phone),
        currency=_text((payload.get("CurrencyRef") or {}).get("value")),
        provider_created_at=_datetime((payload.get("MetaData") or {}).get("CreateTime")),
        provider_updated_at=_datetime((payload.get("MetaData") or {}).get("LastUpdatedTime")),
        # QuickBooks soft-deletes customers by clearing Active rather than
        # removing them; CDC reports hard deletes separately.
        deleted=payload.get("Active") is False,
    )


# ---------------------------------------------------------------------------
# Invoice
# ---------------------------------------------------------------------------


def derive_invoice_status(
    payload: dict[str, Any], amount: Decimal, balance: Decimal
) -> InvoiceStatus:
    """QuickBooks exposes no single paid/overdue field, so we compute one.

    **Never returns an overdue state.** `status` is provider payment state only;
    overdue-ness is derived per request in the organization's timezone
    (DATA_MODEL §4.4). Storing it would be a column that is wrong every night
    between a due date passing and the next job run.
    """
    if payload.get("void") is True or str(payload.get("PrivateNote", "")).startswith("Voided"):
        return InvoiceStatus.VOID
    # A zero-total invoice that QuickBooks reports as pending is a draft; a
    # zero-total one that is posted is simply paid.
    if balance <= 0 and amount > 0:
        return InvoiceStatus.PAID
    if 0 < balance < amount:
        return InvoiceStatus.PARTIALLY_PAID
    if balance >= amount and amount > 0:
        return InvoiceStatus.OPEN
    return InvoiceStatus.DRAFT


def map_invoice(payload: dict[str, Any]) -> RawInvoice:
    amount = _decimal(payload.get("TotalAmt"))
    balance = _decimal(payload.get("Balance"))

    customer_ref = (payload.get("CustomerRef") or {}).get("value")
    if not customer_ref:
        # An invoice with no customer cannot be chased and cannot satisfy the
        # foreign key. Failing loudly beats importing an orphan.
        raise ValueError(f"invoice {payload.get('Id')} has no CustomerRef")

    return RawInvoice(
        external_id=str(payload["Id"]),
        customer_external_id=str(customer_ref),
        amount=amount,
        balance=balance,
        # Stored exactly as reported (QB8). A foreign currency is never a reason
        # to reject an invoice -- that would omit money the business is owed.
        currency=_text((payload.get("CurrencyRef") or {}).get("value")) or "USD",
        status=derive_invoice_status(payload, amount, balance),
        # DocNumber is not unique; providers permit duplicates.
        invoice_number=_text(payload.get("DocNumber")),
        issue_date=_date(payload.get("TxnDate")),
        # Nullable by design. QuickBooks permits an invoice with no due date,
        # and the entire null-handling contract depends on this staying nullable.
        due_date=_date(payload.get("DueDate")),
        payment_link=_text(payload.get("InvoiceLink")),
        provider_updated_at=_datetime((payload.get("MetaData") or {}).get("LastUpdatedTime")),
    )


# ---------------------------------------------------------------------------
# Payment
# ---------------------------------------------------------------------------


def map_payments(payload: dict[str, Any]) -> list[RawPayment]:
    """One QuickBooks payment becomes N canonical allocations.

    A payment settling three invoices yields three records sharing an
    `external_id` and differing in `invoice_external_id` -- which is exactly why
    the invoice is part of the natural key. Collapsing them into one row would
    lose which invoices were actually settled.

    A payment with no `Line` entries is unapplied (a credit on account). It is
    kept with `invoice_external_id=None` rather than dropped: it is real money,
    and Phase 3 needs it to state a customer's balance honestly.
    """
    customer_ref = (payload.get("CustomerRef") or {}).get("value")
    if not customer_ref:
        raise ValueError(f"payment {payload.get('Id')} has no CustomerRef")

    external_id = str(payload["Id"])
    currency = _text((payload.get("CurrencyRef") or {}).get("value")) or "USD"
    paid_at = _datetime(payload.get("TxnDate")) or None
    txn_date = _date(payload.get("TxnDate"))
    updated = _datetime((payload.get("MetaData") or {}).get("LastUpdatedTime"))

    if paid_at is None and txn_date is not None:
        paid_at = datetime.combine(txn_date, datetime.min.time()).replace(
            tzinfo=updated.tzinfo if updated else None
        )

    allocations: list[RawPayment] = []
    for line in payload.get("Line") or []:
        for linked in line.get("LinkedTxn") or []:
            if linked.get("TxnType") != "Invoice":
                # Payments can link to credit memos and deposits too; those are
                # not invoices and are outside Phase 2's three entities.
                continue
            allocations.append(
                RawPayment(
                    external_id=external_id,
                    customer_external_id=str(customer_ref),
                    amount=_decimal(line.get("Amount")),
                    currency=currency,
                    invoice_external_id=str(linked.get("TxnId")),
                    paid_at=paid_at,
                    provider_updated_at=updated,
                )
            )

    if not allocations:
        allocations.append(
            RawPayment(
                external_id=external_id,
                customer_external_id=str(customer_ref),
                amount=_decimal(payload.get("TotalAmt")),
                currency=currency,
                invoice_external_id=None,
                paid_at=paid_at,
                provider_updated_at=updated,
            )
        )
    return allocations


def map_company(payload: dict[str, Any], realm_id: str) -> CompanyInfo:
    return CompanyInfo(
        external_company_id=realm_id,
        name=_text(payload.get("CompanyName")) or _text(payload.get("LegalName")),
    )


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Webhooks -- CloudEvents v1.0 (QB2a)
# ---------------------------------------------------------------------------


def _event_realm(event: dict[str, Any]) -> str:
    """Extract the QuickBooks company id from a CloudEvents envelope.

    **Sources disagree on the field name.** Intuit's own CloudEvents sample app
    uses `intuitaccountid`; a secondary migration guide uses the standard
    CloudEvents `subject` -- and explicitly disclaims its own accuracy. Both are
    accepted.

    A few lines here buy immunity from the failure mode that actually matters: a
    parser that silently drops every event because a field is spelled
    differently than the documentation implied. Live sandbox delivery settles
    which one arrives, and `parse_cloudevents_webhook` logs the shape it saw.
    """
    for key in ("intuitaccountid", "intuitAccountId", "subject"):
        value = event.get(key)
        if value:
            return str(value)
    return ""


def _event_entity_id(event: dict[str, Any]) -> str:
    """The changed entity's id. Same dual-shape tolerance as the realm."""
    for key in ("intuitentityid", "intuitEntityId"):
        value = event.get(key)
        if value:
            return str(value)
    data = event.get("data")
    if isinstance(data, dict):
        for key in ("id", "Id", "entityId"):
            value = data.get(key)
            if value:
                return str(value)
    return ""


def _is_version_segment(segment: str) -> bool:
    return len(segment) > 1 and segment[0] == "v" and segment[1:].isdigit()


def _parse_event_type(raw_type: str) -> tuple[str, str]:
    """Split a CloudEvents `type` into (entity, operation).

    Two conventions are in circulation:

        qbo.customer.created.v1
        com.intuit.quickbooks.accounting.invoice.updated

    Both place entity and operation as the last meaningful segments, so this
    reads from the RIGHT rather than trying to match a prefix. That is what lets
    one function handle both without branching on vendor naming -- and what will
    keep it working if Intuit adds another prefix.
    """
    segments = [s for s in raw_type.split(".") if s and not _is_version_segment(s)]
    if len(segments) < 2:
        return "", ""
    return segments[-2].capitalize(), segments[-1].capitalize()


def parse_cloudevents_webhook(payload: Any) -> list[ChangeNotification]:
    """Parse the **CloudEvents v1.0** envelope (QB2a).

    The legacy `eventNotifications` format is deliberately not implemented: its
    migration deadline (2026-07-31) had already passed when this was written, so
    building it would have shipped dead code on day one.

    Accepts either a bare event object or an array of them -- the sources
    disagree, and a single delivery may legitimately carry events for **several
    QuickBooks companies** (QB10). Each notification carries its own realm so the
    caller routes them independently; treating the first realm as authoritative
    for the batch would misroute another tenant's notification.

    An event missing its id, realm, or type is **skipped and logged, never
    guessed at**. Inventing a realm would route a stranger's data into somebody's
    ledger.
    """
    events = payload if isinstance(payload, list) else [payload]

    notifications: list[ChangeNotification] = []
    for event in events:
        if not isinstance(event, dict):
            continue

        event_id = str(event.get("id") or "")
        realm = _event_realm(event)
        entity, operation = _parse_event_type(str(event.get("type") or ""))

        if not (event_id and realm and entity):
            log.warning(
                "quickbooks.webhook.unrecognised_event_shape",
                has_id=bool(event_id),
                has_realm=bool(realm),
                has_entity=bool(entity),
                keys=sorted(event.keys())[:12],
            )
            continue

        notifications.append(
            ChangeNotification(
                external_company_id=realm,
                entity=entity,
                external_id=_event_entity_id(event),
                operation=operation,
                event_id=event_id,
                changed_at=_datetime(event.get("time")),
            )
        )
    return notifications
