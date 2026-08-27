"""Keyset pagination under every supported sort -- exit criterion E8.

The property under test is the one that fails invisibly: a full traversal must
return **every row exactly once**. A cursor anchored to a column the query does
not order by still produces plausible-looking pages, each of which repeats some
rows and skips others, and nothing about any single page looks wrong.

The null boundary gets its own attention. `due_date` is nullable, orderings put
nulls last, and the transition into the trailing null block is exactly where
keyset pagination breaks in practice.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from chase.repositories.invoices import INVOICE_SORTS
from tests.conftest import TEST_DB_NAME, auth

OWNER_DSN = f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}"

#: Enough rows that a small page size forces several boundaries, including one
#: inside the null block.
TOTAL_INVOICES = 23
WITHOUT_DUE_DATE = 7


@pytest.fixture
async def paged_ledger(client: Any, owner_context: dict[str, Any]) -> Any:
    """A ledger with duplicate sort values and a substantial null block.

    Duplicates matter: without a stable tiebreaker, rows sharing a sort value
    can be returned twice or skipped at a page boundary.
    """
    organization_id = owner_context["organization"]["id"]
    engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
    customer_id = str(uuid.uuid4())
    ids: list[str] = []

    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO customers (id, organization_id, provider, external_id, name,"
                " currency) VALUES (:cid, :oid, 'QUICKBOOKS', 'c-page', 'Page Co', 'USD')"
            ),
            {"cid": customer_id, "oid": organization_id},
        )
        for index in range(TOTAL_INVOICES):
            invoice_id = str(uuid.uuid4())
            ids.append(invoice_id)
            has_due = index >= WITHOUT_DUE_DATE
            # Deliberate duplicates: several invoices share a due date and a
            # balance, so the id tiebreaker is doing real work.
            due = f"CURRENT_DATE - {index % 5}" if has_due else "NULL"
            balance = f"{100 + (index % 4) * 50}.00"
            connection.execute(
                text(
                    "INSERT INTO invoices (id, organization_id, customer_id, provider,"
                    " external_id, invoice_number, amount, balance, currency, issue_date,"
                    f" due_date, status) VALUES (:iid, :oid, :cid, 'QUICKBOOKS', :ext, :ext,"
                    f" :bal, :bal, 'USD', CURRENT_DATE - {index + 30}, {due}, 'OPEN')"
                ),
                {
                    "iid": invoice_id,
                    "oid": organization_id,
                    "cid": customer_id,
                    "ext": f"page-{index:03d}",
                    "bal": balance,
                },
            )
    engine.dispose()
    return {"ids": ids, "customer_id": customer_id, "token": owner_context["token"]}


async def traverse(client: Any, token: str, *, sort: str, page_size: int) -> list[str]:
    """Walk every page, following the cursor, collecting ids in order."""
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(50):  # generous guard against a non-terminating cursor
        params: dict[str, Any] = {"sort": sort, "limit": page_size}
        if cursor:
            params["cursor"] = cursor
        response = await client.get("/api/v1/invoices", params=params, headers=auth(token))
        assert response.status_code == 200, response.text
        body = response.json()
        collected.extend(row["id"] for row in body["data"])
        cursor = body["next_cursor"]
        if cursor is None:
            return collected
    raise AssertionError("cursor never terminated")


@pytest.mark.parametrize("sort", sorted(INVOICE_SORTS))
@pytest.mark.parametrize("page_size", [1, 4, 7])
async def test_full_traversal_returns_every_row_exactly_once(
    client: Any, paged_ledger: dict[str, Any], sort: str, page_size: int
) -> None:
    """**Exit criterion E8.** No repeats, no gaps, under every allowed sort."""
    seen = await traverse(client, paged_ledger["token"], sort=sort, page_size=page_size)

    assert len(seen) == TOTAL_INVOICES, f"{sort} @ {page_size}: wrong number of rows"
    assert len(set(seen)) == TOTAL_INVOICES, f"{sort} @ {page_size}: a row was repeated"
    assert set(seen) == set(paged_ledger["ids"]), f"{sort} @ {page_size}: a row was skipped"


@pytest.mark.parametrize("sort", ["due_date", "-due_date"])
async def test_traversal_crosses_the_null_due_date_boundary_cleanly(
    client: Any, paged_ledger: dict[str, Any], sort: str
) -> None:
    """The null block is a real position, and the boundary into it is where
    keyset pagination usually breaks."""
    seen = await traverse(client, paged_ledger["token"], sort=sort, page_size=3)

    assert len(set(seen)) == TOTAL_INVOICES

    # Nulls sort last in both directions, so the trailing rows are exactly the
    # invoices with no due date.
    page = await client.get(
        "/api/v1/invoices",
        params={"sort": sort, "limit": 100},
        headers=auth(paged_ledger["token"]),
    )
    rows = page.json()["data"]
    tail = rows[-WITHOUT_DUE_DATE:]
    assert all(row["due_date"] is None for row in tail), "nulls must sort last"
    assert all(row["days_overdue"] is None for row in tail)


async def test_a_cursor_from_a_different_sort_is_rejected(
    client: Any, paged_ledger: dict[str, Any]
) -> None:
    """**Exit criterion E8.**

    Answering it would return a position in a *different* ordering: plausible
    rows, silently wrong. The client changed the sort and must start again.
    """
    first = (
        await client.get(
            "/api/v1/invoices",
            params={"sort": "due_date", "limit": 2},
            headers=auth(paged_ledger["token"]),
        )
    ).json()
    cursor = first["next_cursor"]
    assert cursor is not None

    replayed = await client.get(
        "/api/v1/invoices",
        params={"sort": "-balance", "limit": 2, "cursor": cursor},
        headers=auth(paged_ledger["token"]),
    )
    assert replayed.status_code == 400
    assert "sort order" in replayed.json()["error"]["message"]


async def test_a_tampered_cursor_is_rejected(client: Any, paged_ledger: dict[str, Any]) -> None:
    """Without the signature an attacker edits the anchor and the query is still
    perfectly valid SQL, just pointed somewhere we never intended."""
    first = (
        await client.get(
            "/api/v1/invoices",
            params={"sort": "due_date", "limit": 2},
            headers=auth(paged_ledger["token"]),
        )
    ).json()
    payload, _signature = first["next_cursor"].split(".", 1)

    forged = await client.get(
        "/api/v1/invoices",
        params={"sort": "due_date", "limit": 2, "cursor": f"{payload}.AAAAAAAAAAAAAAAAAAAAAA"},
        headers=auth(paged_ledger["token"]),
    )
    assert forged.status_code == 400


async def test_the_last_page_reports_no_cursor(client: Any, paged_ledger: dict[str, Any]) -> None:
    body = (
        await client.get(
            "/api/v1/invoices",
            params={"sort": "due_date", "limit": 100},
            headers=auth(paged_ledger["token"]),
        )
    ).json()
    assert len(body["data"]) == TOTAL_INVOICES
    assert body["next_cursor"] is None


async def test_customer_scoped_invoice_pages_traverse_cleanly(
    client: Any, paged_ledger: dict[str, Any]
) -> None:
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(50):
        params: dict[str, Any] = {"limit": 5, "sort": "-balance"}
        if cursor:
            params["cursor"] = cursor
        body = (
            await client.get(
                f"/api/v1/customers/{paged_ledger['customer_id']}/invoices",
                params=params,
                headers=auth(paged_ledger["token"]),
            )
        ).json()
        collected.extend(row["id"] for row in body["data"])
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert len(set(collected)) == TOTAL_INVOICES
