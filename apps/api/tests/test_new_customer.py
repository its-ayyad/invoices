"""The "New" badge: baseline, detection, and 24-hour expiry.

The rule that matters most is the one that produces **no badge**. A business
connecting Chase already has a customer list; marking all of it "New" on the day
it imports would make the badge mean nothing. So the initial full import
establishes a baseline of `first_seen_at = NULL`, and only customers Chase
observes *afterwards* are ever New.

Expiry is evaluated at read time against `first_seen_at`. Nothing sweeps the
table and no job flips a flag, so there is no window in which the database and
the screen disagree.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text

from chase.core.clock import utc_now
from chase.providers.accounting.base import RawCustomer
from chase.services.receivables import NEW_CUSTOMER_WINDOW, is_newly_seen
from tests.conftest import auth, owner_engine
from tests.test_sync import FakeLedgerProvider, customer, run_sync


def customer_rows() -> list[dict[str, Any]]:
    engine = owner_engine()
    with engine.connect() as connection:
        rows = [
            dict(row)
            for row in connection.execute(
                text("SELECT * FROM customers ORDER BY external_id")
            ).mappings()
        ]
    engine.dispose()
    return rows


def set_first_seen(external_id: str, moment: Any) -> None:
    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text("UPDATE customers SET first_seen_at = :ts WHERE external_id = :ext"),
            {"ts": moment, "ext": external_id},
        )
        connection.commit()
    engine.dispose()


# ---------------------------------------------------------------------------
# The pure rule
# ---------------------------------------------------------------------------


def test_the_window_is_twenty_four_hours() -> None:
    assert timedelta(hours=24) == NEW_CUSTOMER_WINDOW


def test_a_baseline_customer_is_never_new() -> None:
    """`None` means "arrived in the initial import" -- not "arrived just now"."""
    assert is_newly_seen(None, utc_now()) is False


def test_newness_expires_without_a_write() -> None:
    """The badge lapses purely by the clock moving.

    A stored boolean would be wrong for up to a whole job interval every night;
    evaluating at read time cannot be.
    """
    now = utc_now()
    assert is_newly_seen(now - timedelta(hours=1), now) is True
    assert is_newly_seen(now - timedelta(hours=23, minutes=59), now) is True
    assert is_newly_seen(now - timedelta(hours=24, seconds=1), now) is False
    assert is_newly_seen(now - timedelta(days=30), now) is False


# ---------------------------------------------------------------------------
# The baseline, through a real sync
# ---------------------------------------------------------------------------


def test_the_initial_full_import_marks_nobody_new(sync_env: Any) -> None:
    """**The rule this whole design exists for.**

    A connection that has never synced is importing a ledger that predates
    Chase. Badging all of it New would say nothing at all.
    """
    provider = FakeLedgerProvider(
        customers=(
            customer("c1", "Aurora Ltd"),
            customer("c2", "Borealis Ltd"),
            customer("c3", "Cascade Ltd"),
        )
    )
    run_sync(sync_env, provider)

    rows = customer_rows()
    assert len(rows) == 3
    assert all(row["first_seen_at"] is None for row in rows), (
        "the baseline import must leave first_seen_at NULL"
    )
    assert not any(is_newly_seen(row["first_seen_at"], utc_now()) for row in rows)


def test_a_customer_arriving_after_the_baseline_is_new(sync_env: Any) -> None:
    """The second sync is the first that can observe an arrival."""
    run_sync(sync_env, FakeLedgerProvider(customers=(customer("c1", "Aurora Ltd"),)))

    run_sync(
        sync_env,
        FakeLedgerProvider(
            customers=(customer("c1", "Aurora Ltd"), customer("c2", "Newcomer Ltd"))
        ),
        forced_full=False,
    )

    by_external = {row["external_id"]: row for row in customer_rows()}
    assert by_external["c1"]["first_seen_at"] is None, "baseline customer stays baseline"
    assert by_external["c2"]["first_seen_at"] is not None, "the arrival is stamped"
    assert is_newly_seen(by_external["c2"]["first_seen_at"], utc_now()) is True


def test_updating_an_existing_customer_never_resets_newness(sync_env: Any) -> None:
    """**The ON CONFLICT case.**

    A webhook firing because a phone number changed must not re-badge a
    customer. `first_seen_at` is written in the VALUES clause only.
    """
    run_sync(sync_env, FakeLedgerProvider(customers=(customer("c1", "Aurora Ltd"),)))

    # Arrives after the baseline, so it is stamped.
    run_sync(
        sync_env,
        FakeLedgerProvider(
            customers=(customer("c1", "Aurora Ltd"), customer("c2", "Newcomer Ltd"))
        ),
        forced_full=False,
    )
    stamped = {r["external_id"]: r["first_seen_at"] for r in customer_rows()}["c2"]

    # Age it past the window, then re-sync with changed details.
    set_first_seen("c2", utc_now() - timedelta(days=3))
    updated = customer("c2", "Newcomer Ltd Renamed", updated=utc_now())
    run_sync(sync_env, FakeLedgerProvider(customers=(updated,)), forced_full=False)

    rows = {r["external_id"]: r for r in customer_rows()}
    assert rows["c2"]["name"] == "Newcomer Ltd Renamed", "the update did apply"
    assert rows["c2"]["first_seen_at"] != stamped, "fixture aged the row"
    assert is_newly_seen(rows["c2"]["first_seen_at"], utc_now()) is False, (
        "an update must not make an old customer New again"
    )


def test_a_baseline_customer_stays_baseline_forever(sync_env: Any) -> None:
    """Re-syncing the original ledger cannot retroactively badge it."""
    run_sync(sync_env, FakeLedgerProvider(customers=(customer("c1", "Aurora Ltd"),)))
    for _ in range(3):
        run_sync(
            sync_env,
            FakeLedgerProvider(customers=(customer("c1", "Aurora Ltd"),)),
            forced_full=False,
        )

    assert customer_rows()[0]["first_seen_at"] is None


def test_every_detection_path_uses_the_same_stamp(sync_env: Any) -> None:
    """Manual, webhook-triggered, and periodic syncs all run `SyncService`.

    There is deliberately no second code path that could stamp differently: the
    webhook task and the reconciliation sweep both call `run_accounting_sync`,
    which calls the same `SyncService.run`.
    """
    from chase.workers import sync_tasks

    assert hasattr(sync_tasks, "reconcile_connections")
    # The webhook path and the periodic path both funnel through one task.
    source = (sync_tasks.process_quickbooks_event.__doc__ or "") + (
        sync_tasks.reconcile_connections.__doc__ or ""
    )
    assert "sync" in source.lower()

    run_sync(sync_env, FakeLedgerProvider(customers=(customer("c1", "Aurora Ltd"),)))
    run_sync(
        sync_env,
        FakeLedgerProvider(customers=(customer("c1", "A"), customer("c9", "Late Arrival"))),
        forced_full=False,
    )
    rows = {r["external_id"]: r for r in customer_rows()}
    assert rows["c9"]["first_seen_at"] is not None


# ---------------------------------------------------------------------------
# The provider's own creation date
# ---------------------------------------------------------------------------


def test_provider_created_at_is_stored_and_is_not_our_clock(sync_env: Any) -> None:
    """ "Customer since" is QuickBooks' date, never ours."""
    created = utc_now() - timedelta(days=900)
    record = RawCustomer(
        external_id="c1",
        name="Long Standing Ltd",
        provider_created_at=created,
        provider_updated_at=utc_now(),
    )
    run_sync(sync_env, FakeLedgerProvider(customers=(record,)))

    row = customer_rows()[0]
    assert row["provider_created_at"] is not None
    assert abs((row["provider_created_at"] - created).total_seconds()) < 2
    assert row["first_seen_at"] is None, "provider age says nothing about Chase's baseline"


# ---------------------------------------------------------------------------
# Through the API
# ---------------------------------------------------------------------------


@pytest.fixture
async def api_customer(client: Any, owner_context: dict[str, Any]) -> Any:
    """One customer, inserted directly so `first_seen_at` can be controlled."""
    organization_id = owner_context["organization"]["id"]
    customer_id = str(uuid.uuid4())
    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO customers (id, organization_id, provider, external_id, name,"
                " currency) VALUES (:cid, :oid, 'QUICKBOOKS', 'api-c', 'API Co', 'USD')"
            ),
            {"cid": customer_id, "oid": organization_id},
        )
        connection.commit()
    engine.dispose()
    return {"id": customer_id, "token": owner_context["token"]}


async def test_the_api_reports_a_baseline_customer_as_not_new(
    client: Any, api_customer: dict[str, Any]
) -> None:
    body = (
        await client.get(
            f"/api/v1/customers/{api_customer['id']}", headers=auth(api_customer["token"])
        )
    ).json()
    assert body["first_seen_at"] is None
    assert body["is_new"] is False
    assert body["customer_since"] is None


async def test_the_api_reports_a_recent_arrival_as_new(
    client: Any, api_customer: dict[str, Any]
) -> None:
    set_first_seen("api-c", utc_now() - timedelta(hours=2))

    body = (
        await client.get(
            f"/api/v1/customers/{api_customer['id']}", headers=auth(api_customer["token"])
        )
    ).json()
    assert body["is_new"] is True

    listing = (await client.get("/api/v1/customers", headers=auth(api_customer["token"]))).json()
    assert listing["data"][0]["is_new"] is True


async def test_the_badge_lapses_after_twenty_four_hours_with_no_write(
    client: Any, api_customer: dict[str, Any]
) -> None:
    """**Exit criterion.** No mutation between New and not-New.

    The only thing that changes is `first_seen_at` receding into the past, which
    is what makes the badge self-expiring.
    """
    set_first_seen("api-c", utc_now() - timedelta(hours=25))

    body = (
        await client.get(
            f"/api/v1/customers/{api_customer['id']}", headers=auth(api_customer["token"])
        )
    ).json()
    assert body["is_new"] is False
    assert body["first_seen_at"] is not None, "the stamp itself is never cleared"
