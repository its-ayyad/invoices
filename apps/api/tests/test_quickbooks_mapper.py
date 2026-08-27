"""The QuickBooks mapper: provider JSON in, canonical records out.

These are the tests that catch a silent money bug. Every case here is a shape
QuickBooks actually produces, and several of them are cases the Phase 0 docs
called out specifically because getting them wrong is invisible: a null due date
becoming zero, a split payment collapsing into one row, a float losing cents.

No network, no database -- pure functions over recorded payload shapes.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from chase.models.enums import InvoiceStatus
from chase.providers.accounting.quickbooks import mapper


def invoice_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "Id": "148",
        "DocNumber": "1032",
        "TotalAmt": 1200.50,
        "Balance": 1200.50,
        "TxnDate": "2026-07-01",
        "DueDate": "2026-07-31",
        "CurrencyRef": {"value": "USD"},
        "CustomerRef": {"value": "58"},
        "MetaData": {"LastUpdatedTime": "2026-07-02T09:15:00-07:00"},
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# Money
# ---------------------------------------------------------------------------


def test_amounts_are_exact_decimals_not_floats() -> None:
    """`Decimal(0.1)` is not `Decimal("0.1")`.

    QuickBooks sends JSON numbers, which Python parses to float. Converting
    float -> Decimal directly preserves the binary rounding error, and on a
    ledger those cents accumulate into a balance that will not reconcile.
    """
    invoice = mapper.map_invoice(invoice_payload(TotalAmt=0.1, Balance=0.1))

    assert invoice.amount == Decimal("0.1")
    assert str(invoice.amount) == "0.1"
    assert isinstance(invoice.amount, Decimal)


def test_missing_amounts_default_to_zero_not_none() -> None:
    invoice = mapper.map_invoice(invoice_payload(TotalAmt=None, Balance=None))
    assert invoice.amount == Decimal("0")
    assert invoice.balance == Decimal("0")


# ---------------------------------------------------------------------------
# Status derivation -- and the absence of OVERDUE
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("total", "balance", "expected"),
    [
        (1000, 0, InvoiceStatus.PAID),
        (1000, 400, InvoiceStatus.PARTIALLY_PAID),
        (1000, 1000, InvoiceStatus.OPEN),
        (0, 0, InvoiceStatus.DRAFT),
    ],
)
def test_status_is_derived_from_balance_versus_total(
    total: float, balance: float, expected: InvoiceStatus
) -> None:
    """QuickBooks exposes no single paid field, so the mapper computes one."""
    invoice = mapper.map_invoice(invoice_payload(TotalAmt=total, Balance=balance))
    assert invoice.status is expected


def test_no_mapping_can_ever_produce_an_overdue_status() -> None:
    """**Overdue is never stored** (DATA_MODEL 4.4).

    It is derived per request in the organization's timezone. A stored column
    would be wrong every night between a due date passing and the next job run,
    and would be a second source of truth about money.
    """
    assert not hasattr(InvoiceStatus, "OVERDUE")

    long_overdue = mapper.map_invoice(
        invoice_payload(DueDate="2020-01-01", TotalAmt=500, Balance=500)
    )
    assert long_overdue.status is InvoiceStatus.OPEN


# ---------------------------------------------------------------------------
# The null due date
# ---------------------------------------------------------------------------


def test_absent_due_date_maps_to_none_never_a_default() -> None:
    """A null due date must stay null all the way to the UI.

    `null` and `0` mean different things -- "no due date on record" versus "due
    today" -- and Phase 4's policy rule P5a depends on telling them apart.
    """
    invoice = mapper.map_invoice(invoice_payload(DueDate=None))
    assert invoice.due_date is None

    del_payload = invoice_payload()
    del del_payload["DueDate"]
    assert mapper.map_invoice(del_payload).due_date is None


def test_malformed_due_date_becomes_none_rather_than_crashing() -> None:
    """One bad date must not abort an import of five thousand invoices."""
    assert mapper.map_invoice(invoice_payload(DueDate="not-a-date")).due_date is None


def test_dates_parse_as_calendar_dates() -> None:
    invoice = mapper.map_invoice(invoice_payload())
    assert invoice.issue_date == date(2026, 7, 1)
    assert invoice.due_date == date(2026, 7, 31)


def test_provider_updated_at_stays_timezone_aware() -> None:
    """The stale-write guard compares this against an aware column.

    A naive datetime here raises `TypeError` at exactly the comparison that
    protects the ledger from out-of-order pages.
    """
    invoice = mapper.map_invoice(invoice_payload())
    assert invoice.provider_updated_at is not None
    assert invoice.provider_updated_at.tzinfo is not None


# ---------------------------------------------------------------------------
# Currency (QB8)
# ---------------------------------------------------------------------------


def test_foreign_currency_is_stored_as_reported_never_rejected() -> None:
    """Rejecting a currency would silently omit money the business is owed."""
    invoice = mapper.map_invoice(invoice_payload(CurrencyRef={"value": "EUR"}))
    assert invoice.currency == "EUR"


def test_an_invoice_without_a_customer_is_refused() -> None:
    """It cannot be chased and cannot satisfy the foreign key."""
    payload = invoice_payload()
    del payload["CustomerRef"]
    with pytest.raises(ValueError, match="CustomerRef"):
        mapper.map_invoice(payload)


# ---------------------------------------------------------------------------
# Split payments -- the case the natural key exists for
# ---------------------------------------------------------------------------


def test_a_payment_spanning_three_invoices_becomes_three_allocations() -> None:
    """One provider payment, three canonical rows sharing an external_id.

    This is precisely why `invoice_id` is part of the payments natural key.
    Collapsing them would lose which invoices were settled and understate what
    the customer actually paid.
    """
    payload = {
        "Id": "900",
        "TotalAmt": 600,
        "TxnDate": "2026-07-15",
        "CurrencyRef": {"value": "USD"},
        "CustomerRef": {"value": "58"},
        "MetaData": {"LastUpdatedTime": "2026-07-15T10:00:00-07:00"},
        "Line": [
            {"Amount": 100, "LinkedTxn": [{"TxnId": "148", "TxnType": "Invoice"}]},
            {"Amount": 200, "LinkedTxn": [{"TxnId": "149", "TxnType": "Invoice"}]},
            {"Amount": 300, "LinkedTxn": [{"TxnId": "150", "TxnType": "Invoice"}]},
        ],
    }
    allocations = mapper.map_payments(payload)

    assert len(allocations) == 3
    assert {a.invoice_external_id for a in allocations} == {"148", "149", "150"}
    assert {a.external_id for a in allocations} == {"900"}
    assert sum(a.amount for a in allocations) == Decimal("600")


def test_an_unapplied_payment_is_kept_with_no_invoice() -> None:
    """A credit on account is real money; dropping it misstates the balance."""
    payload = {
        "Id": "901",
        "TotalAmt": 250,
        "TxnDate": "2026-07-16",
        "CurrencyRef": {"value": "USD"},
        "CustomerRef": {"value": "58"},
        "MetaData": {"LastUpdatedTime": "2026-07-16T10:00:00-07:00"},
        "Line": [],
    }
    allocations = mapper.map_payments(payload)

    assert len(allocations) == 1
    assert allocations[0].invoice_external_id is None
    assert allocations[0].amount == Decimal("250")


def test_non_invoice_linked_transactions_are_ignored() -> None:
    """Payments can link to credit memos and deposits; those are out of scope."""
    payload = {
        "Id": "902",
        "TotalAmt": 100,
        "TxnDate": "2026-07-17",
        "CurrencyRef": {"value": "USD"},
        "CustomerRef": {"value": "58"},
        "MetaData": {"LastUpdatedTime": "2026-07-17T10:00:00-07:00"},
        "Line": [
            {"Amount": 100, "LinkedTxn": [{"TxnId": "148", "TxnType": "Invoice"}]},
            {"Amount": 50, "LinkedTxn": [{"TxnId": "77", "TxnType": "CreditMemo"}]},
        ],
    }
    allocations = mapper.map_payments(payload)
    assert len(allocations) == 1
    assert allocations[0].invoice_external_id == "148"


# ---------------------------------------------------------------------------
# Customer
# ---------------------------------------------------------------------------


def test_customer_prefers_display_name_and_reads_nested_contact_fields() -> None:
    customer = mapper.map_customer(
        {
            "Id": "58",
            "DisplayName": "Aurora Design Ltd",
            "CompanyName": "Aurora Design Limited",
            "PrimaryEmailAddr": {"Address": "ap@aurora.example.com"},
            "PrimaryPhone": {"FreeFormNumber": "+44 20 7946 0000"},
            "CurrencyRef": {"value": "GBP"},
            "MetaData": {"LastUpdatedTime": "2026-07-01T08:00:00-07:00"},
        }
    )
    assert customer.name == "Aurora Design Ltd"
    assert customer.email == "ap@aurora.example.com"
    assert customer.currency == "GBP"
    assert customer.deleted is False


def test_inactive_customer_is_marked_deleted_not_dropped() -> None:
    """Provider-side removal is a soft delete -- audit logs reference these rows."""
    customer = mapper.map_customer({"Id": "59", "DisplayName": "Gone Ltd", "Active": False})
    assert customer.deleted is True


def test_customer_without_a_name_still_maps() -> None:
    """A nameless row is better than an aborted import."""
    assert mapper.map_customer({"Id": "60"}).name == "(unnamed)"


# ---------------------------------------------------------------------------
# CloudEvents v1.0 webhook envelope (QB2a)
# ---------------------------------------------------------------------------
#
# The legacy `eventNotifications` envelope is NOT tested because it is not
# implemented: its migration deadline (2026-07-31) had already passed when this
# was written. Testing it would be testing dead code.
#
# Sources disagree on the exact field names, so the parser accepts both
# documented shapes and both are asserted here. See PHASE_2_PLAN §9 [C].


def test_intuit_sample_shape_parses() -> None:
    """`intuitaccountid` / `intuitentityid`, `qbo.<entity>.<op>.v1`."""
    events = mapper.parse_cloudevents_webhook(
        [
            {
                "specversion": "1.0",
                "id": "b7e1-evt-1",
                "type": "qbo.invoice.updated.v1",
                "intuitaccountid": "9130347",
                "intuitentityid": "148",
                "time": "2026-08-27T10:00:00Z",
            }
        ]
    )
    assert len(events) == 1
    event = events[0]
    assert event.event_id == "b7e1-evt-1"
    assert event.external_company_id == "9130347"
    assert event.entity == "Invoice"
    assert event.operation == "Updated"
    assert event.external_id == "148"


def test_secondary_guide_shape_also_parses() -> None:
    """`subject` for the realm, `com.intuit.quickbooks.accounting.<entity>.<op>`.

    Accepting both is what stops a field-name disagreement becoming a parser
    that silently drops every event.
    """
    events = mapper.parse_cloudevents_webhook(
        [
            {
                "specversion": "1.0",
                "id": "b7e1-evt-2",
                "type": "com.intuit.quickbooks.accounting.customer.created",
                "subject": "9130347",
                "data": {"id": "58"},
                "time": "2026-08-27T10:01:00Z",
            }
        ]
    )
    assert len(events) == 1
    assert events[0].entity == "Customer"
    assert events[0].operation == "Created"
    assert events[0].external_id == "58"


def test_a_bare_object_is_accepted_as_well_as_an_array() -> None:
    """Object-vs-array is ambiguous between sources; both must work."""
    event = {
        "specversion": "1.0",
        "id": "solo",
        "type": "qbo.payment.created.v1",
        "intuitaccountid": "9130347",
        "intuitentityid": "900",
    }
    assert len(mapper.parse_cloudevents_webhook(event)) == 1
    assert len(mapper.parse_cloudevents_webhook([event])) == 1


def test_one_delivery_can_carry_several_companies() -> None:
    """**QB10.** Each event keeps its own realm so it routes independently.

    Treating the first realm as authoritative for the batch would deliver one
    tenant's notification into another tenant's ledger.
    """
    events = mapper.parse_cloudevents_webhook(
        [
            {
                "specversion": "1.0",
                "id": "e1",
                "type": "qbo.invoice.updated.v1",
                "intuitaccountid": "AAA",
                "intuitentityid": "1",
            },
            {
                "specversion": "1.0",
                "id": "e2",
                "type": "qbo.invoice.updated.v1",
                "intuitaccountid": "BBB",
                "intuitentityid": "2",
            },
        ]
    )
    assert {e.external_company_id for e in events} == {"AAA", "BBB"}
    assert {e.event_id for e in events} == {"e1", "e2"}


def test_the_event_id_is_carried_through_as_the_idempotency_key() -> None:
    """**QB3a.** It goes straight into `webhook_events.external_event_id`."""
    events = mapper.parse_cloudevents_webhook(
        [
            {
                "specversion": "1.0",
                "id": "5f2c9a10-uuid",
                "type": "qbo.customer.created.v1",
                "intuitaccountid": "9130347",
                "intuitentityid": "58",
            }
        ]
    )
    assert events[0].event_id == "5f2c9a10-uuid"


def test_an_event_missing_its_realm_is_skipped_not_guessed() -> None:
    """Inventing a realm would route a stranger's data into someone's ledger."""
    events = mapper.parse_cloudevents_webhook(
        [{"specversion": "1.0", "id": "e1", "type": "qbo.invoice.updated.v1"}]
    )
    assert events == []


def test_an_event_missing_its_id_is_skipped() -> None:
    """Without an id there is no idempotency key, so a replay could duplicate."""
    events = mapper.parse_cloudevents_webhook(
        [{"specversion": "1.0", "type": "qbo.invoice.updated.v1", "intuitaccountid": "A"}]
    )
    assert events == []


def test_an_empty_or_junk_payload_yields_nothing_rather_than_raising() -> None:
    assert mapper.parse_cloudevents_webhook([]) == []
    assert mapper.parse_cloudevents_webhook({}) == []
    assert mapper.parse_cloudevents_webhook(["not-an-object"]) == []
