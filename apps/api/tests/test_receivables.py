"""Receivables: the arithmetic, the null contract, timezone, and currency.

These are the Phase 3 exit criteria a document can assert and only a real
database can settle. Every test runs against real PostgreSQL as the non-owner
role, with a ledger seeded through raw SQL as the owner -- the sync pipeline has
its own suite, and routing fixtures through OAuth would make these fail for
reasons unrelated to receivables.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from tests.conftest import TEST_DB_NAME, auth

OWNER_DSN = f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}"


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


class Ledger:
    """A tiny fixture DSL, so each test reads as the scenario it describes."""

    def __init__(self, organization_id: str) -> None:
        self.organization_id = organization_id
        self._engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
        self.customers: dict[str, str] = {}
        self.invoices: dict[str, str] = {}

    def customer(self, tag: str, *, name: str | None = None) -> str:
        customer_id = str(uuid.uuid4())
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO customers (id, organization_id, provider, external_id, name,"
                    " currency) VALUES (:cid, :oid, 'QUICKBOOKS', :ext, :name, 'USD')"
                ),
                {
                    "cid": customer_id,
                    "oid": self.organization_id,
                    "ext": f"c-{tag}",
                    "name": name or f"Customer {tag}",
                },
            )
        self.customers[tag] = customer_id
        return customer_id

    def invoice(
        self,
        tag: str,
        customer_tag: str,
        *,
        amount: str = "1000.00",
        balance: str | None = None,
        status: str = "OPEN",
        due_in_days: int | None = -30,
        issued_days_ago: int = 60,
        currency: str = "USD",
        deleted: bool = False,
    ) -> str:
        """``due_in_days`` is relative to today; ``None`` means no due date."""
        invoice_id = str(uuid.uuid4())
        due = "NULL" if due_in_days is None else f"CURRENT_DATE + {due_in_days}"
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO invoices (id, organization_id, customer_id, provider,"
                    " external_id, invoice_number, amount, balance, currency, issue_date,"
                    f" due_date, status, deleted_at) VALUES (:iid, :oid, :cid, 'QUICKBOOKS',"
                    f" :ext, :num, :amt, :bal, :cur, CURRENT_DATE - {issued_days_ago}, {due},"
                    " :st, :del)"
                ),
                {
                    "iid": invoice_id,
                    "oid": self.organization_id,
                    "cid": self.customers[customer_tag],
                    "ext": f"i-{tag}",
                    "num": f"INV-{tag}",
                    "amt": amount,
                    "bal": amount if balance is None else balance,
                    "cur": currency,
                    "st": status,
                    "del": "now()" if deleted else None,
                },
            )
        self.invoices[tag] = invoice_id
        return invoice_id

    def payment(
        self,
        tag: str,
        customer_tag: str,
        invoice_tag: str | None,
        *,
        amount: str = "100.00",
        paid_days_ago: int = 1,
        currency: str = "USD",
    ) -> str:
        payment_id = str(uuid.uuid4())
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO payments (id, organization_id, customer_id, invoice_id,"
                    " provider, external_id, amount, currency, paid_at) VALUES (:pid, :oid,"
                    f" :cid, :iid, 'QUICKBOOKS', :ext, :amt, :cur, now() - interval"
                    f" '{paid_days_ago} days')"
                ),
                {
                    "pid": payment_id,
                    "oid": self.organization_id,
                    "cid": self.customers[customer_tag],
                    "iid": self.invoices[invoice_tag] if invoice_tag else None,
                    "ext": f"p-{tag}",
                    "amt": amount,
                    "cur": currency,
                },
            )
        return payment_id

    def set_timezone(self, name: str) -> None:
        with self._engine.connect() as connection:
            connection.execute(
                text("UPDATE organizations SET timezone = :tz WHERE id = :oid"),
                {"tz": name, "oid": self.organization_id},
            )

    def dispose(self) -> None:
        self._engine.dispose()


@pytest.fixture
async def ledger(client: Any, owner_context: dict[str, Any]) -> Any:
    book = Ledger(owner_context["organization"]["id"])
    yield book
    book.dispose()


def token(owner_context: dict[str, Any]) -> dict[str, str]:
    return auth(owner_context["token"])


# ---------------------------------------------------------------------------
# Arithmetic -- exit criteria E1, E2
# ---------------------------------------------------------------------------


async def test_outstanding_overdue_and_due_soon_are_exact(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    ledger.customer("a")
    ledger.invoice("overdue", "a", amount="1500.25", due_in_days=-10)
    ledger.invoice("soon", "a", amount="900.75", due_in_days=1)
    ledger.invoice("later", "a", amount="600.00", due_in_days=45)
    ledger.invoice("paid", "a", amount="400.00", balance="0.00", status="PAID")

    body = (await client.get("/api/v1/invoices/summary", headers=token(owner_context))).json()
    usd = next(row for row in body["currencies"] if row["currency"] == "USD")

    assert Decimal(usd["outstanding"]) == Decimal("3001.00")
    assert Decimal(usd["overdue"]) == Decimal("1500.25")
    assert Decimal(usd["due_soon"]) == Decimal("900.75")
    assert usd["overdue_count"] == 1

    # `due_soon` is a highlight WITHIN `not_yet_due`, not a fourth slice:
    # 900.75 due soon + 600.00 due later.
    assert Decimal(usd["not_yet_due"]) == Decimal("1500.75")
    assert Decimal(usd["due_soon"]) < Decimal(usd["not_yet_due"])

    # ...and the three partition members still reconcile exactly.
    assert Decimal(usd["overdue"]) + Decimal(usd["not_yet_due"]) + Decimal(
        usd["no_due_date"]
    ) == Decimal(usd["outstanding"])


async def test_the_summary_identity_reconciles_to_the_cent(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """**Exit criterion E2.** overdue + not_yet_due + no_due_date = outstanding.

    A reconciliation error in an AR report destroys trust in the product faster
    than a missing feature does, so the identity is asserted rather than assumed.
    """
    ledger.customer("a")
    ledger.invoice("i1", "a", amount="1234.56", due_in_days=-90)
    ledger.invoice("i2", "a", amount="77.77", due_in_days=2)
    ledger.invoice("i3", "a", amount="0.03", due_in_days=400)
    ledger.invoice("i4", "a", amount="500.01", due_in_days=None)

    body = (await client.get("/api/v1/invoices/summary", headers=token(owner_context))).json()
    usd = next(row for row in body["currencies"] if row["currency"] == "USD")

    parts = Decimal(usd["overdue"]) + Decimal(usd["not_yet_due"]) + Decimal(usd["no_due_date"])
    assert parts == Decimal(usd["outstanding"]) == Decimal("1812.37")


async def test_aging_buckets_sum_exactly_to_overdue(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """**Exit criterion E2**, the second identity."""
    ledger.customer("a")
    ledger.invoice("b1", "a", amount="10.00", due_in_days=-5, issued_days_ago=40)
    ledger.invoice("b2", "a", amount="20.00", due_in_days=-45, issued_days_ago=80)
    ledger.invoice("b3", "a", amount="30.00", due_in_days=-75, issued_days_ago=120)
    ledger.invoice("b4", "a", amount="40.00", due_in_days=-400, issued_days_ago=500)
    ledger.invoice("nodue", "a", amount="55.00", due_in_days=None)

    aging = (await client.get("/api/v1/invoices/aging", headers=token(owner_context))).json()
    usd = next(row for row in aging["currencies"] if row["currency"] == "USD")
    by_bucket = {b["bucket"]: Decimal(b["amount"]) for b in usd["buckets"]}

    assert by_bucket["1_30"] == Decimal("10.00")
    assert by_bucket["31_60"] == Decimal("20.00")
    assert by_bucket["61_90"] == Decimal("30.00")
    assert by_bucket["90_plus"] == Decimal("40.00")
    assert by_bucket["no_due_date"] == Decimal("55.00")

    summary = (await client.get("/api/v1/invoices/summary", headers=token(owner_context))).json()
    overdue = Decimal(next(r for r in summary["currencies"] if r["currency"] == "USD")["overdue"])
    aged = sum((by_bucket[k] for k in ("1_30", "31_60", "61_90", "90_plus")), start=Decimal(0))
    assert aged == overdue == Decimal("100.00")


# ---------------------------------------------------------------------------
# Partial payments -- exit criterion E5
# ---------------------------------------------------------------------------


async def test_a_partially_paid_invoice_counts_its_balance_not_its_amount(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """**Exit criterion E5.** Counting `amount` would overstate receivables by
    everything already collected."""
    ledger.customer("a")
    ledger.invoice(
        "part",
        "a",
        amount="10000.00",
        balance="1000.00",
        status="PARTIALLY_PAID",
        due_in_days=-20,
    )

    body = (await client.get("/api/v1/invoices/summary", headers=token(owner_context))).json()
    usd = next(row for row in body["currencies"] if row["currency"] == "USD")

    assert Decimal(usd["outstanding"]) == Decimal("1000.00")
    assert Decimal(usd["overdue"]) == Decimal("1000.00"), (
        "part payment is not a late-ness exemption"
    )


async def test_amount_paid_is_display_only_and_does_not_derive_balance(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """`balance` is the provider's (invariant I1); `amount_paid` merely sums
    the allocations we happen to know about, and the two may legitimately
    disagree after a credit note."""
    ledger.customer("a")
    ledger.invoice(
        "part",
        "a",
        amount="10000.00",
        balance="1000.00",
        status="PARTIALLY_PAID",
        due_in_days=-20,
    )
    ledger.payment("p1", "a", "part", amount="3000.00")

    detail = (
        await client.get(
            f"/api/v1/invoices/{ledger.invoices['part']}", headers=token(owner_context)
        )
    ).json()

    assert Decimal(detail["balance"]) == Decimal("1000.0000")
    assert Decimal(detail["amount_paid"]) == Decimal("3000.00")
    assert len(detail["payments"]) == 1


# ---------------------------------------------------------------------------
# The null contract -- exit criterion E4
# ---------------------------------------------------------------------------


async def test_a_null_due_date_yields_null_days_overdue_never_zero(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """**Exit criterion E4.**

    `null` means "no due date on record"; `0` means "due today". Collapsing them
    would destroy a distinction policy rule P5a depends on.
    """
    ledger.customer("a")
    ledger.invoice("nodue", "a", due_in_days=None)
    ledger.invoice("today", "a", due_in_days=0)

    page = (await client.get("/api/v1/invoices", headers=token(owner_context))).json()
    by_id = {row["id"]: row for row in page["data"]}

    no_due = by_id[ledger.invoices["nodue"]]
    due_today = by_id[ledger.invoices["today"]]

    assert no_due["days_overdue"] is None
    assert no_due["due_date"] is None
    assert no_due["collection_state"] == "no_due_date"

    assert due_today["days_overdue"] == 0, "due today is 0, and that is a different fact"
    assert due_today["collection_state"] == "due_soon"


async def test_a_null_due_date_is_in_no_overdue_figure_but_is_outstanding(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    ledger.customer("a")
    ledger.invoice("nodue", "a", amount="250.00", due_in_days=None)

    body = (await client.get("/api/v1/invoices/summary", headers=token(owner_context))).json()
    usd = next(row for row in body["currencies"] if row["currency"] == "USD")

    assert Decimal(usd["overdue"]) == Decimal(0)
    assert usd["overdue_count"] == 0
    assert Decimal(usd["due_soon"]) == Decimal(0)
    assert Decimal(usd["outstanding"]) == Decimal("250.00"), "the money is still owed"
    assert usd["no_due_date_count"] == 1


async def test_the_no_due_date_filter_reaches_them(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    ledger.customer("a")
    ledger.invoice("nodue", "a", due_in_days=None)
    ledger.invoice("dated", "a", due_in_days=-5)

    page = (
        await client.get(
            "/api/v1/invoices", params={"status": "no_due_date"}, headers=token(owner_context)
        )
    ).json()
    assert [row["id"] for row in page["data"]] == [ledger.invoices["nodue"]]


async def test_the_overdue_filter_never_returns_a_null_due_date(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    ledger.customer("a")
    ledger.invoice("nodue", "a", due_in_days=None)
    ledger.invoice("late", "a", due_in_days=-5)

    page = (
        await client.get(
            "/api/v1/invoices", params={"status": "overdue"}, headers=token(owner_context)
        )
    ).json()
    assert [row["id"] for row in page["data"]] == [ledger.invoices["late"]]


# ---------------------------------------------------------------------------
# Timezone -- exit criterion E3
# ---------------------------------------------------------------------------


async def test_overdue_is_evaluated_in_the_organizations_timezone(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """**Exit criterion E3.**

    This is the test that fails the moment anyone reaches for `CURRENT_DATE`:
    two organizations at the same instant disagree about the same invoice for
    roughly nineteen hours of every day.
    """
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    ledger.customer("a")

    now = datetime.now(UTC)
    auckland = now.astimezone(ZoneInfo("Pacific/Auckland")).date()
    los_angeles = now.astimezone(ZoneInfo("America/Los_Angeles")).date()

    if auckland == los_angeles:
        pytest.skip("the two zones share a calendar date at this instant")

    # Due on the earlier of the two dates: already past in Auckland, still today
    # (or future) in Los Angeles.
    delta = (los_angeles - now.date()).days
    ledger.invoice("edge", "a", due_in_days=delta)

    ledger.set_timezone("Pacific/Auckland")
    ahead = (await client.get("/api/v1/invoices/summary", headers=token(owner_context))).json()

    ledger.set_timezone("America/Los_Angeles")
    behind = (await client.get("/api/v1/invoices/summary", headers=token(owner_context))).json()

    ahead_overdue = next(r for r in ahead["currencies"] if r["currency"] == "USD")["overdue_count"]
    behind_overdue = next(r for r in behind["currencies"] if r["currency"] == "USD")[
        "overdue_count"
    ]

    assert ahead["as_of"] != behind["as_of"], "the two organizations see different dates"
    assert ahead_overdue == 1
    assert behind_overdue == 0


# ---------------------------------------------------------------------------
# Currency -- exit criterion E6
# ---------------------------------------------------------------------------


async def test_no_endpoint_returns_a_cross_currency_sum(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """**Exit criterion E6.**

    Adding 1,000 USD to 1,000 EUR produces 2,000 of nothing, and converting
    would need an exchange rate we have no source or policy for.
    """
    ledger.customer("a")
    ledger.invoice("usd", "a", amount="1000.00", currency="USD", due_in_days=-5)
    ledger.invoice("eur", "a", amount="1000.00", currency="EUR", due_in_days=-5)

    body = (await client.get("/api/v1/invoices/summary", headers=token(owner_context))).json()
    by_currency = {row["currency"]: row for row in body["currencies"]}

    assert set(by_currency) == {"USD", "EUR"}
    assert Decimal(by_currency["USD"]["outstanding"]) == Decimal("1000.00")
    assert Decimal(by_currency["EUR"]["outstanding"]) == Decimal("1000.00")
    assert not any(
        Decimal(row["outstanding"]) == Decimal("2000.00") for row in body["currencies"]
    ), "a cross-currency total leaked"


async def test_aging_is_also_per_currency(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    ledger.customer("a")
    ledger.invoice("usd", "a", amount="10.00", currency="USD", due_in_days=-5)
    ledger.invoice("eur", "a", amount="20.00", currency="EUR", due_in_days=-5)

    body = (await client.get("/api/v1/invoices/aging", headers=token(owner_context))).json()
    assert {row["currency"] for row in body["currencies"]} == {"USD", "EUR"}


async def test_money_is_serialised_as_a_string_never_a_json_number(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """JSON numbers are IEEE 754 doubles; a large invoice would lose precision."""
    ledger.customer("a")
    ledger.invoice("big", "a", amount="12345678.91", due_in_days=-1)

    raw = (await client.get("/api/v1/invoices/summary", headers=token(owner_context))).json()
    amount = raw["currencies"][0]["outstanding"]

    assert isinstance(amount, str)
    assert Decimal(amount) == Decimal("12345678.91")


# ---------------------------------------------------------------------------
# Soft deletes -- exit criterion E7
# ---------------------------------------------------------------------------


async def test_a_soft_deleted_invoice_is_invisible_everywhere(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """**Exit criterion E7.** Absent from lists, aggregates, and metrics; 404 by id."""
    ledger.customer("a")
    ledger.invoice("live", "a", amount="100.00", due_in_days=-5)
    ledger.invoice("gone", "a", amount="999.00", due_in_days=-5, deleted=True)

    page = (await client.get("/api/v1/invoices", headers=token(owner_context))).json()
    assert [row["id"] for row in page["data"]] == [ledger.invoices["live"]]

    body = (await client.get("/api/v1/invoices/summary", headers=token(owner_context))).json()
    usd = next(row for row in body["currencies"] if row["currency"] == "USD")
    assert Decimal(usd["outstanding"]) == Decimal("100.00")

    detail = await client.get(
        f"/api/v1/invoices/{ledger.invoices['gone']}", headers=token(owner_context)
    )
    assert detail.status_code == 404


# ---------------------------------------------------------------------------
# Needs Attention -- exit criterion E12
# ---------------------------------------------------------------------------


async def test_attention_ranks_by_exposure_not_by_lateness_alone(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """**Exit criterion E12.**

    A $40 invoice 200 days late must not outrank a $40,000 invoice 45 days late.
    """
    ledger.customer("a")
    ledger.invoice("tiny_ancient", "a", amount="40.00", due_in_days=-200, issued_days_ago=260)
    ledger.invoice("large_recent", "a", amount="40000.00", due_in_days=-45, issued_days_ago=90)

    body = (await client.get("/api/v1/receivables/attention", headers=token(owner_context))).json()
    order = [item["invoice"]["id"] for item in body["data"]]

    assert order[0] == ledger.invoices["large_recent"]
    assert order[1] == ledger.invoices["tiny_ancient"]


async def test_attention_reasons_are_structured_not_prose(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """The client composes the sentence; Phase 4 swaps the ranker underneath."""
    ledger.customer("a")
    ledger.invoice("late", "a", amount="500.00", due_in_days=-10)

    body = (await client.get("/api/v1/receivables/attention", headers=token(owner_context))).json()
    reason = body["data"][0]["reason"]

    assert set(reason) == {"days_overdue", "balance", "currency"}
    assert reason["days_overdue"] == 10
    assert Decimal(reason["balance"]) == Decimal("500.0000")


async def test_a_not_yet_due_invoice_is_never_on_the_shortlist(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    ledger.customer("a")
    ledger.invoice("future", "a", amount="900.00", due_in_days=30, issued_days_ago=1)

    body = (await client.get("/api/v1/receivables/attention", headers=token(owner_context))).json()
    assert body["data"] == []


async def test_an_aged_invoice_with_no_due_date_becomes_eligible(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """It is not overdue -- nothing was promised -- but it is still unpaid money,
    and a ledger full of them must not hide its receivables."""
    ledger.customer("a")
    ledger.invoice("fresh", "a", amount="100.00", due_in_days=None, issued_days_ago=2)
    ledger.invoice("aged", "a", amount="100.00", due_in_days=None, issued_days_ago=120)

    body = (await client.get("/api/v1/receivables/attention", headers=token(owner_context))).json()
    ids = [item["invoice"]["id"] for item in body["data"]]

    assert ids == [ledger.invoices["aged"]]
    assert body["data"][0]["reason"]["days_overdue"] is None, "eligible, but not overdue"


# ---------------------------------------------------------------------------
# Filters and search
# ---------------------------------------------------------------------------


async def test_min_amount_filters_by_balance_not_amount(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """The user is filtering by what is still owed."""
    ledger.customer("a")
    ledger.invoice(
        "mostly_paid",
        "a",
        amount="9000.00",
        balance="50.00",
        status="PARTIALLY_PAID",
        due_in_days=-5,
    )
    ledger.invoice("small_open", "a", amount="500.00", due_in_days=-5)

    page = (
        await client.get(
            "/api/v1/invoices", params={"min_amount": "100"}, headers=token(owner_context)
        )
    ).json()
    assert [row["id"] for row in page["data"]] == [ledger.invoices["small_open"]]


async def test_search_matches_invoice_number_and_customer_name(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    ledger.customer("acme", name="Acme Industries")
    ledger.customer("other", name="Zenith Ltd")
    ledger.invoice("1042", "acme", due_in_days=-5)
    ledger.invoice("2000", "other", due_in_days=-5)

    by_number = (
        await client.get(
            "/api/v1/invoices", params={"search": "INV-1042"}, headers=token(owner_context)
        )
    ).json()
    assert [row["id"] for row in by_number["data"]] == [ledger.invoices["1042"]]

    by_name = (
        await client.get(
            "/api/v1/invoices", params={"search": "acme"}, headers=token(owner_context)
        )
    ).json()
    assert [row["id"] for row in by_name["data"]] == [ledger.invoices["1042"]]


async def test_an_unknown_filter_or_sort_is_a_400(
    client: Any, owner_context: dict[str, Any], ledger: Ledger
) -> None:
    """Allowlisted vocabulary only -- no generic filter DSL."""
    bad_status = await client.get(
        "/api/v1/invoices", params={"status": "promised"}, headers=token(owner_context)
    )
    assert bad_status.status_code == 400

    bad_sort = await client.get(
        "/api/v1/invoices", params={"sort": "balance;DROP"}, headers=token(owner_context)
    )
    assert bad_sort.status_code == 400
