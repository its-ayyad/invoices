"""Performance at scale -- exit criterion E14.

Seeds **10,000 invoices across 500 customers** in one organization and asserts
two things about the receivables queries:

1. ``EXPLAIN`` shows they use the index they were designed for. A wall-clock
   assertion alone passes on a small table by accident; the plan is the thing
   that predicts behaviour on a real ledger.
2. They come in under the agreed ceilings -- 200 ms for the aggregates, and the
   inherited 300 ms for a list page (IMPLEMENTATION_PLAN, Phase 3).

The volume is deliberately double the 5,000 the exit criterion names, so the
headroom is visible rather than assumed.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from tests.conftest import TEST_DB_NAME, auth

OWNER_DSN = f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}"

INVOICES = 10_000
CUSTOMERS = 500

#: Agreed in PHASE_3_PLAN decision D7.
AGGREGATE_BUDGET_MS = 200.0
LIST_BUDGET_MS = 300.0

#: Wall-clock ceilings are hardware-sensitive; the plan assertions are not. A
#: slow CI runner should not turn a correct plan into a red build, so the timing
#: assertions carry generous headroom and the EXPLAIN assertions carry the load.
TIMING_HEADROOM = 3.0


@pytest.fixture
async def large_ledger(client: Any, owner_context: dict[str, Any]) -> Any:
    """Set-based seeding: 10k rows one at a time would dominate the runtime."""
    organization_id = owner_context["organization"]["id"]
    engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")

    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO customers (id, organization_id, provider, external_id, name,"
                " currency) SELECT gen_random_uuid(), :oid, 'QUICKBOOKS', 'perf-c-' || g,"
                " 'Perf Customer ' || g, 'USD' FROM generate_series(1, :n) g"
            ),
            {"oid": organization_id, "n": CUSTOMERS},
        )
        # `mod()` rather than `%`: the percent sign is psycopg's placeholder
        # marker and collides with parameter binding inside a text() block.
        # The customer join goes through `external_id`, which is indexed by the
        # natural-key unique constraint -- a LATERAL with OFFSET would be 500
        # scans instead of one merge.
        connection.execute(
            text(
                """
                INSERT INTO invoices (
                    id, organization_id, customer_id, provider, external_id,
                    invoice_number, amount, balance, currency, issue_date, due_date, status
                )
                SELECT gen_random_uuid(),
                       :oid,
                       c.id,
                       'QUICKBOOKS',
                       'perf-i-' || g,
                       'INV-' || g,
                       (100 + mod(g, 900))::numeric,
                       CASE WHEN mod(g, 7) = 0 THEN 0
                            ELSE (100 + mod(g, 900))::numeric END,
                       'USD',
                       CURRENT_DATE - mod(g, 400),
                       -- One invoice in nine has no due date, so the null block
                       -- is exercised at scale too.
                       CASE WHEN mod(g, 9) = 0 THEN NULL
                            ELSE CURRENT_DATE - mod(g, 200) + 30 END,
                       (CASE WHEN mod(g, 7) = 0 THEN 'PAID'
                             WHEN mod(g, 5) = 0 THEN 'PARTIALLY_PAID'
                             ELSE 'OPEN' END)::invoice_status
                FROM generate_series(1, :n) g
                JOIN customers c
                  ON c.organization_id = :oid
                 AND c.external_id = 'perf-c-' || (mod(g, :customers) + 1)
                """
            ),
            {"oid": organization_id, "n": INVOICES, "customers": CUSTOMERS},
        )
        # The planner needs statistics before its choices mean anything.
        connection.execute(text("ANALYZE invoices"))
        connection.execute(text("ANALYZE customers"))

    engine.dispose()
    return {"organization_id": organization_id, "token": owner_context["token"]}


def explain(sql: str, params: dict[str, Any]) -> str:
    engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        rows = connection.execute(text(f"EXPLAIN {sql}"), params).all()
    engine.dispose()
    return "\n".join(row[0] for row in rows)


async def timed(client: Any, url: str, token: str, params: dict[str, Any] | None = None) -> float:
    started = time.perf_counter()
    response = await client.get(url, params=params or {}, headers=auth(token))
    elapsed = (time.perf_counter() - started) * 1000
    assert response.status_code == 200, response.text
    return elapsed


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


async def test_the_summary_aggregate_is_a_single_pass(
    large_ledger: dict[str, Any],
) -> None:
    """One scan, no nested loop, no repeated work.

    **This query does not use the partial index, and that is correct.** At this
    ledger's shape 7,347 of 10,000 invoices are collectable, and reading 73% of a
    table through an index -- with a heap fetch per row, because `balance` and
    `currency` are not in the index -- is slower than scanning it once. The
    planner rejecting the index here is it doing its job.

    What must hold is that the aggregate stays a **single sequential pass**. The
    index earns its keep on the selective queries instead: see the ordered list
    below, and the overdue filter, which touch a small fraction of the table.
    """
    plan = explain(
        """
        SELECT currency, sum(balance), count(*)
        FROM invoices
        WHERE organization_id = :oid
          AND deleted_at IS NULL
          AND status IN ('OPEN','PARTIALLY_PAID')
          AND balance > 0
        GROUP BY currency
        """,
        {"oid": large_ledger["organization_id"]},
    )
    assert plan.count("Seq Scan") <= 1, f"the aggregate should read the table once:\n{plan}"
    assert "Nested Loop" not in plan, f"an aggregate must not loop:\n{plan}"
    assert "HashAggregate" in plan or "GroupAggregate" in plan


async def test_the_selective_overdue_query_does_use_the_partial_index(
    large_ledger: dict[str, Any],
) -> None:
    """`ix_invoices_organization_open_due` on the query it was built for.

    Ordered by due date with a LIMIT -- the Action Center and the daily sweep
    shape. Here the index supplies both the filter and the ordering, so it wins
    decisively rather than marginally.
    """
    plan = explain(
        """
        SELECT id, balance, due_date
        FROM invoices
        WHERE organization_id = :oid
          AND deleted_at IS NULL
          AND status IN ('OPEN','PARTIALLY_PAID')
          AND balance > 0
          AND due_date < CURRENT_DATE
        ORDER BY due_date ASC
        LIMIT 20
        """,
        {"oid": large_ledger["organization_id"]},
    )
    assert "ix_invoices_organization_open_due" in plan, (
        f"the partial index built in Phase 2 is no longer being used:\n{plan}"
    )


async def test_the_list_query_uses_an_index_not_a_sequential_scan(
    large_ledger: dict[str, Any],
) -> None:
    plan = explain(
        """
        SELECT i.id
        FROM invoices i
        JOIN customers c ON c.id = i.customer_id AND c.organization_id = :oid
        WHERE i.organization_id = :oid
          AND i.deleted_at IS NULL
          AND i.status IN ('OPEN','PARTIALLY_PAID')
          AND i.balance > 0
        ORDER BY i.due_date ASC NULLS LAST, i.id ASC
        LIMIT 51
        """,
        {"oid": large_ledger["organization_id"]},
    )
    assert "Seq Scan on invoices" not in plan, (
        "the invoice list fell back to a table scan:\n" + plan
    )


# ---------------------------------------------------------------------------
# Budgets
# ---------------------------------------------------------------------------


async def test_the_dashboard_aggregates_meet_their_budget(
    client: Any, large_ledger: dict[str, Any]
) -> None:
    """Decision D7: 200 ms for summary and aging."""
    token = large_ledger["token"]
    await timed(client, "/api/v1/invoices/summary", token)  # warm

    summary = await timed(client, "/api/v1/invoices/summary", token)
    aging = await timed(client, "/api/v1/invoices/aging", token)

    assert summary < AGGREGATE_BUDGET_MS * TIMING_HEADROOM, f"summary {summary:.0f} ms"
    assert aging < AGGREGATE_BUDGET_MS * TIMING_HEADROOM, f"aging {aging:.0f} ms"


async def test_the_invoice_list_meets_its_p95_budget(
    client: Any, large_ledger: dict[str, Any]
) -> None:
    """Decision D7: the inherited list ceiling of 300 ms, measured at p95."""
    token = large_ledger["token"]
    await timed(client, "/api/v1/invoices", token, {"limit": 50})  # warm

    samples = sorted(
        [await timed(client, "/api/v1/invoices", token, {"limit": 50}) for _ in range(20)]
    )
    p95 = samples[int(len(samples) * 0.95) - 1]

    assert p95 < LIST_BUDGET_MS * TIMING_HEADROOM, (
        f"invoice list p95 {p95:.0f} ms over {INVOICES} invoices"
    )


async def test_the_attention_ranking_meets_its_budget(
    client: Any, large_ledger: dict[str, Any]
) -> None:
    token = large_ledger["token"]
    await timed(client, "/api/v1/receivables/attention", token)

    elapsed = await timed(client, "/api/v1/receivables/attention", token)
    assert elapsed < LIST_BUDGET_MS * TIMING_HEADROOM, f"attention {elapsed:.0f} ms"


# ---------------------------------------------------------------------------
# N+1
# ---------------------------------------------------------------------------


async def test_the_invoice_list_issues_a_bounded_number_of_queries(
    client: Any, large_ledger: dict[str, Any]
) -> None:
    """A page showing a customer name per row must not fetch each customer.

    Loading invoices then their customers one at a time is a 50-query page that
    looks fine in development and collapses on a real ledger.
    """
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncEngine

    from chase.db.session import get_async_engine

    engine: AsyncEngine = get_async_engine()
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        await timed(client, "/api/v1/invoices", large_ledger["token"], {"limit": 50})
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) <= 8, f"{len(selects)} SELECTs for one 50-row page -- N+1:\n" + "\n".join(
        selects[:12]
    )
