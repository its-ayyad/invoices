"""Customer behavioural metrics: the threshold, the formula, and the NULLs.

The single most important property here is the one that produces **no number**.
Below three completed invoices the average delay, its standard deviation, and the
reliability score are all `NULL` -- and on a freshly connected ledger that is the
*default* state, not an edge case. The live sandbox has 29 customers and not one
of them clears the bar.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from chase.repositories.metrics import (
    MIN_COMPLETED_INVOICES_FOR_STATISTICS,
    reliability_score,
)
from tests.conftest import TEST_DB_NAME, auth, owner_engine

OWNER_DSN = f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}"


# ---------------------------------------------------------------------------
# The formula, in isolation -- exit criterion E10
# ---------------------------------------------------------------------------


def test_the_formula_matches_ai_md_exactly() -> None:
    """**Exit criterion E10.** Transparent and explainable, per AI.md 2."""
    # 100 - (10 x 1.0) - (4 x 0.5) - 0 - (2 x 3) = 82
    assert (
        reliability_score(
            average_delay_days=Decimal(10), stddev_days=Decimal(4), overdue_invoice_count=2
        )
        == 82
    )
    # A flawless payer with nothing outstanding.
    assert (
        reliability_score(
            average_delay_days=Decimal(0), stddev_days=Decimal(0), overdue_invoice_count=0
        )
        == 100
    )


def test_the_formula_clamps_rather_than_going_negative() -> None:
    assert (
        reliability_score(
            average_delay_days=Decimal(365), stddev_days=Decimal(200), overdue_invoice_count=50
        )
        == 0
    )


def test_early_payment_is_credited_not_floored() -> None:
    """A customer who reliably pays early is a real fact worth keeping.

    `clamp(delay, 0, 60)` means an early payer scores like a punctual one rather
    than being penalised -- but the *delay average itself* keeps its sign, which
    is what Phase 4's rule P8 reads.
    """
    assert (
        reliability_score(
            average_delay_days=Decimal(-7), stddev_days=Decimal(1), overdue_invoice_count=0
        )
        == 100
    )


def test_unknown_inputs_produce_no_score() -> None:
    """Never a default of 50 or 100 -- inventing confidence is worse than
    admitting ignorance."""
    assert (
        reliability_score(average_delay_days=None, stddev_days=Decimal(1), overdue_invoice_count=0)
        is None
    )
    assert (
        reliability_score(average_delay_days=Decimal(1), stddev_days=None, overdue_invoice_count=0)
        is None
    )


def test_broken_promises_are_zero_because_promises_cannot_exist_yet() -> None:
    """Arithmetically correct, not a placeholder.

    The `promises` table arrives in Phase 4. Until then no promise can have been
    made, so none can have been broken -- and the default must not later be
    "corrected" to NULL, which would suppress every score in the product.
    """
    from chase.repositories.metrics import BROKEN_PROMISE_COUNT_UNTIL_PHASE_4

    assert BROKEN_PROMISE_COUNT_UNTIL_PHASE_4 == 0
    with_default = reliability_score(
        average_delay_days=Decimal(0), stddev_days=Decimal(0), overdue_invoice_count=0
    )
    explicit = reliability_score(
        average_delay_days=Decimal(0),
        stddev_days=Decimal(0),
        overdue_invoice_count=0,
        broken_promise_count=0,
    )
    assert with_default == explicit == 100


# ---------------------------------------------------------------------------
# The recompute, against a real database
# ---------------------------------------------------------------------------


class MetricsLedger:
    def __init__(self, organization_id: str) -> None:
        self.organization_id = organization_id
        self._engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
        self.customer_id = str(uuid.uuid4())
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO customers (id, organization_id, provider, external_id, name,"
                    " currency) VALUES (:cid, :oid, 'QUICKBOOKS', 'c-metrics', 'Metrics Co',"
                    " 'USD')"
                ),
                {"cid": self.customer_id, "oid": organization_id},
            )

    def settled_invoice(self, tag: str, *, delay_days: int, amount: str = "1000.00") -> None:
        """A PAID invoice settled ``delay_days`` after its due date."""
        invoice_id = str(uuid.uuid4())
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO invoices (id, organization_id, customer_id, provider,"
                    " external_id, invoice_number, amount, balance, currency, issue_date,"
                    " due_date, status) VALUES (:iid, :oid, :cid, 'QUICKBOOKS', :ext, :ext,"
                    " :amt, '0.00', 'USD', CURRENT_DATE - 120, CURRENT_DATE - 90, 'PAID')"
                ),
                {
                    "iid": invoice_id,
                    "oid": self.organization_id,
                    "cid": self.customer_id,
                    "ext": f"i-{tag}",
                    "amt": amount,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO payments (id, organization_id, customer_id, invoice_id,"
                    " provider, external_id, amount, currency, paid_at) VALUES (:pid, :oid,"
                    f" :cid, :iid, 'QUICKBOOKS', :ext, :amt, 'USD', (CURRENT_DATE - 90 +"
                    f" {delay_days})::timestamptz)"
                ),
                {
                    "pid": str(uuid.uuid4()),
                    "oid": self.organization_id,
                    "cid": self.customer_id,
                    "iid": invoice_id,
                    "ext": f"p-{tag}",
                    "amt": amount,
                },
            )

    def open_invoice(self, tag: str, *, overdue_days: int = 10) -> None:
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO invoices (id, organization_id, customer_id, provider,"
                    " external_id, invoice_number, amount, balance, currency, issue_date,"
                    f" due_date, status) VALUES (:iid, :oid, :cid, 'QUICKBOOKS', :ext, :ext,"
                    f" '500.00', '500.00', 'USD', CURRENT_DATE - 60, CURRENT_DATE -"
                    f" {overdue_days}, 'OPEN')"
                ),
                {
                    "iid": str(uuid.uuid4()),
                    "oid": self.organization_id,
                    "cid": self.customer_id,
                    "ext": f"i-{tag}",
                },
            )

    def recompute(self) -> int:
        """Drive the real service against the real database."""
        from chase.db.session import sync_session_scope
        from chase.services.customer_metrics import CustomerMetricsService

        org_uuid = uuid.UUID(self.organization_id)
        with sync_session_scope(org_uuid) as session:
            return CustomerMetricsService(session).recompute(
                org_uuid,
                [uuid.UUID(self.customer_id)],
                organization_timezone="UTC",
                organization_currency="USD",
            )

    def row(self) -> dict[str, Any]:
        engine = owner_engine()
        with engine.connect() as connection:
            row = dict(
                connection.execute(
                    text("SELECT * FROM customers WHERE id = :cid"), {"cid": self.customer_id}
                )
                .mappings()
                .one()
            )
        engine.dispose()
        return row

    def dispose(self) -> None:
        self._engine.dispose()


@pytest.fixture
async def metrics(client: Any, owner_context: dict[str, Any]) -> Any:
    book = MetricsLedger(owner_context["organization"]["id"])
    yield book
    book.dispose()


async def test_below_the_threshold_all_three_statistics_are_null(
    metrics: MetricsLedger,
) -> None:
    """**Exit criterion E9**, the lower side of the boundary.

    Not just the score: the average and the stddev too. A `NULL` score beside a
    delay silently computed from two invoices would be the same fabrication
    wearing a different hat (AI.md 2.1).
    """
    metrics.settled_invoice("s1", delay_days=5)
    metrics.settled_invoice("s2", delay_days=7)

    assert metrics.recompute() == 1
    row = metrics.row()

    assert row["paid_invoice_count"] == 2
    assert row["average_payment_delay_days"] is None
    assert row["payment_delay_stddev_days"] is None
    assert row["payment_reliability_score"] is None
    assert row["metrics_computed_at"] is not None, "staleness must stay visible"


async def test_at_the_threshold_the_statistics_appear(metrics: MetricsLedger) -> None:
    """**Exit criterion E9**, the upper side. Exactly three is enough."""
    assert MIN_COMPLETED_INVOICES_FOR_STATISTICS == 3

    metrics.settled_invoice("s1", delay_days=4)
    metrics.settled_invoice("s2", delay_days=6)
    metrics.settled_invoice("s3", delay_days=8)

    metrics.recompute()
    row = metrics.row()

    assert row["paid_invoice_count"] == 3
    assert row["average_payment_delay_days"] == Decimal("6.00")
    assert row["payment_delay_stddev_days"] == Decimal("2.00")
    assert row["payment_reliability_score"] == 93  # 100 - 6.0 - 1.0


async def test_a_single_invoice_never_yields_an_average(metrics: MetricsLedger) -> None:
    """The fabrication case, asserted explicitly."""
    metrics.settled_invoice("only", delay_days=30)

    metrics.recompute()
    row = metrics.row()

    assert row["paid_invoice_count"] == 1
    assert row["average_payment_delay_days"] is None


async def test_counts_and_totals_are_zero_not_null(metrics: MetricsLedger) -> None:
    """Zero is a true statement for a count; it is a fabrication for a delay."""
    metrics.recompute()
    row = metrics.row()

    assert row["invoice_count"] == 0
    assert row["paid_invoice_count"] == 0
    assert row["total_invoiced"] == Decimal("0.0000")
    assert row["total_outstanding"] == Decimal("0.0000")
    assert row["average_payment_delay_days"] is None
    assert row["last_payment_at"] is None, "never paid is unknown, not zero"


async def test_early_payment_keeps_its_negative_sign(metrics: MetricsLedger) -> None:
    """`clamp` protects the *score*; the stored average keeps the real number,
    because Phase 4's rule P8 reads it directly."""
    metrics.settled_invoice("e1", delay_days=-10)
    metrics.settled_invoice("e2", delay_days=-8)
    metrics.settled_invoice("e3", delay_days=-6)

    metrics.recompute()
    row = metrics.row()

    assert row["average_payment_delay_days"] == Decimal("-8.00")
    assert row["payment_reliability_score"] == 99  # clamp(-8,0,60)=0; stddev 2 x 0.5


async def test_an_open_invoice_lowers_the_score_but_not_the_delay(
    metrics: MetricsLedger,
) -> None:
    """A partially-paid or open invoice has no settlement date, so it cannot
    contribute a delay -- but it does count as currently overdue."""
    metrics.settled_invoice("s1", delay_days=0)
    metrics.settled_invoice("s2", delay_days=0)
    metrics.settled_invoice("s3", delay_days=0)
    metrics.open_invoice("o1", overdue_days=15)

    metrics.recompute()
    row = metrics.row()

    assert row["average_payment_delay_days"] == Decimal("0.00")
    assert row["payment_reliability_score"] == 97, "100 - (1 overdue x 3)"
    assert row["total_outstanding"] == Decimal("500.0000")


async def test_the_api_reports_unknown_metrics_as_null(
    client: Any, owner_context: dict[str, Any], metrics: MetricsLedger
) -> None:
    """**Exit criterion E15.** The default state of a fresh ledger."""
    metrics.settled_invoice("s1", delay_days=3)
    metrics.recompute()

    body = (
        await client.get(
            f"/api/v1/customers/{metrics.customer_id}", headers=auth(owner_context["token"])
        )
    ).json()

    assert body["payment_reliability_score"] is None
    assert body["average_payment_delay_days"] is None
    assert body["payment_delay_stddev_days"] is None
    assert body["paid_invoice_count"] == 1
    assert body["metrics_computed_at"] is not None
    assert body["totals_currency"] == "USD", "cached totals must say which currency they are in"


async def test_customers_with_null_scores_sort_last(
    client: Any, owner_context: dict[str, Any], metrics: MetricsLedger
) -> None:
    """PostgreSQL puts nulls first on DESC, which would present "we do not know"
    at the top of "worst payers first"."""
    metrics.settled_invoice("s1", delay_days=20)
    metrics.settled_invoice("s2", delay_days=20)
    metrics.settled_invoice("s3", delay_days=20)
    metrics.recompute()

    # A second customer with no history at all.
    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO customers (id, organization_id, provider, external_id, name,"
                " currency) VALUES (:cid, :oid, 'QUICKBOOKS', 'c-empty', 'Empty Co', 'USD')"
            ),
            {"cid": str(uuid.uuid4()), "oid": metrics.organization_id},
        )
        connection.commit()
    engine.dispose()

    page = (
        await client.get(
            "/api/v1/customers",
            params={"sort": "-payment_reliability_score"},
            headers=auth(owner_context["token"]),
        )
    ).json()
    scores = [row["payment_reliability_score"] for row in page["data"]]

    assert scores[0] is not None, "a known score must outrank an unknown one"
    assert scores[-1] is None
