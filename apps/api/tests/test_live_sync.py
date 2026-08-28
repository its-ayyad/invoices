"""Observable sync progress, and automatic updates without a manual click.

Two Phase 3.5 promises are tested here.

**Progress is observable.** A sync the browser started is polled by job id. A
sync it did *not* start -- the automatic first import after OAuth, where the
browser arrived via a redirect from Intuit and never saw a job id -- is
observable through `active_sync_job` on the integrations status.

**The ledger keeps itself current.** A QuickBooks change reaches Chase by
webhook, and the periodic reconciliation sweep is the floor beneath that for
deliveries that never arrive.
"""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import text

from chase.core.clock import utc_now
from tests.conftest import auth, owner_engine


async def connect(client: Any, token: str, *, realm: str = "LIVE-REALM") -> None:
    response = await client.post(
        "/api/v1/integrations/accounting/quickbooks/connect", headers=auth(token)
    )
    state = parse_qs(urlparse(response.json()["authorization_url"]).query)["state"][0]
    callback = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "live-code", "state": state, "realmId": realm},
        follow_redirects=False,
    )
    assert callback.headers["location"].endswith("?status=connected")


def job_rows() -> list[dict[str, Any]]:
    engine = owner_engine()
    with engine.connect() as connection:
        rows = [
            dict(row)
            for row in connection.execute(
                text("SELECT * FROM sync_jobs ORDER BY created_at")
            ).mappings()
        ]
    engine.dispose()
    return rows


def set_job(job_id: str, **columns: Any) -> None:
    assignments = ", ".join(f"{k} = :{k}" for k in columns)
    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            # Column names come from the caller's keyword arguments, which are
            # fixed literals in this file -- never user input.
            text(f"UPDATE sync_jobs SET {assignments} WHERE id = :jid"),
            {**columns, "jid": job_id},
        )
        connection.commit()
    engine.dispose()


# ---------------------------------------------------------------------------
# The automatic first import is observable
# ---------------------------------------------------------------------------


async def test_the_automatic_first_import_is_visible_without_a_job_id(
    client: Any, owner_context: dict[str, Any], stub_provider: Any
) -> None:
    """**The gap Phase 3.5 closes.**

    After OAuth the browser is redirected back from Intuit holding no job id.
    Before this, the only way to learn the import had finished was to reload.
    """
    await connect(client, owner_context["token"])

    body = (await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))).json()[
        "accounting"
    ]

    active = body["active_sync_job"]
    assert active is not None, "the automatic import must be observable"
    assert active["status"] == "QUEUED"
    assert active["records_synced"] == 0
    assert active["id"] == str(job_rows()[0]["id"]), "it is the job that will actually run"


async def test_progress_updates_as_the_job_advances(
    client: Any, owner_context: dict[str, Any], stub_provider: Any
) -> None:
    """The same endpoint reports cumulative records while the worker runs."""
    await connect(client, owner_context["token"])
    job_id = str(job_rows()[0]["id"])

    set_job(job_id, status="RUNNING", records_synced=0, started_at=utc_now())
    first = (await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))).json()[
        "accounting"
    ]["active_sync_job"]
    assert first["status"] == "RUNNING"
    assert first["records_synced"] == 0

    set_job(job_id, records_synced=76)
    second = (
        await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))
    ).json()["accounting"]["active_sync_job"]
    assert second["records_synced"] == 76, "progress must move without a page reload"
    assert second["id"] == first["id"], "and it must be the same job throughout"


async def test_a_finished_job_stops_being_active(
    client: Any, owner_context: dict[str, Any], stub_provider: Any
) -> None:
    """`None` is the client's signal to stop polling and refresh its counts."""
    await connect(client, owner_context["token"])
    job_id = str(job_rows()[0]["id"])

    set_job(job_id, status="SUCCEEDED", records_synced=76, finished_at=utc_now())

    body = (await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))).json()[
        "accounting"
    ]
    assert body["active_sync_job"] is None


@pytest.mark.parametrize("terminal", ["SUCCEEDED", "PARTIAL", "FAILED"])
async def test_every_terminal_state_clears_the_active_job(
    client: Any, owner_context: dict[str, Any], stub_provider: Any, terminal: str
) -> None:
    await connect(client, owner_context["token"])
    set_job(str(job_rows()[0]["id"]), status=terminal, finished_at=utc_now())

    body = (await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))).json()[
        "accounting"
    ]
    assert body["active_sync_job"] is None, f"{terminal} must end the polling"


async def test_no_orphaned_job_is_ever_reported_as_active(
    client: Any, owner_context: dict[str, Any], stub_provider: Any
) -> None:
    """The Phase 2 F1 bug, guarded from the other direction.

    A QUEUED row that no worker will execute would keep the client polling
    forever. Only jobs a worker is actually going to run may be reported, and
    the API creates exactly one such row per sync.
    """
    await connect(client, owner_context["token"])
    rows = job_rows()
    assert len(rows) == 1, "one sync, one job row"

    body = (await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))).json()[
        "accounting"
    ]
    assert body["active_sync_job"]["id"] == str(rows[0]["id"])


async def test_a_manual_sync_is_also_reported_as_active(
    client: Any,
    owner_context: dict[str, Any],
    stub_provider: Any,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    """Both paths converge on the same observable state."""
    await connect(client, owner_context["token"])
    set_job(str(job_rows()[0]["id"]), status="SUCCEEDED", finished_at=utc_now())

    started = (
        await client.post(
            "/api/v1/integrations/accounting/sync",
            json={"full": False},
            headers=auth(owner_context["token"]),
        )
    ).json()

    body = (await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))).json()[
        "accounting"
    ]
    assert body["active_sync_job"]["id"] == started["id"]

    # ...and it is the job the worker was told to execute.
    delivered = [kw for name, kw in enqueued if name == "run_accounting_sync"]
    assert delivered[-1]["job_id"] == started["id"]


async def test_counts_are_reported_alongside_progress(
    client: Any, owner_context: dict[str, Any], stub_provider: Any
) -> None:
    """The client refreshes counts from the same payload it polls."""
    await connect(client, owner_context["token"])
    body = (await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))).json()[
        "accounting"
    ]

    assert body["counts"] == {"customers": 0, "invoices": 0, "payments": 0}
    assert body["last_synced_at"] is None


# ---------------------------------------------------------------------------
# Automatic updates
# ---------------------------------------------------------------------------


def test_the_reconciliation_sweep_is_scheduled() -> None:
    """**The safety net beneath webhooks.**

    Intuit's notifications are aggregated and best-effort. Without a periodic
    floor, one dropped delivery leaves the ledger stale until somebody clicks
    Sync -- the manual step this product exists to remove.
    """
    from chase.config import get_settings
    from chase.workers.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["reconcile-accounting-connections"]
    assert entry["task"] == "chase.workers.sync_tasks.reconcile_connections"
    assert entry["schedule"] == max(60.0, get_settings().quickbooks_sync_interval_minutes * 60.0)


def test_the_sweep_enqueues_only_stale_connections(
    client: Any, owner_context: dict[str, Any], stub_provider: Any, monkeypatch: Any
) -> None:
    """A healthy webhook-fed tenant costs one indexed query and nothing else."""
    import asyncio

    from chase.workers import sync_tasks

    asyncio.get_event_loop()

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(sync_tasks.run_accounting_sync, "delay", lambda **kw: calls.append(kw))

    organization_id = owner_context["organization"]["id"]
    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO accounting_connections (id, organization_id, provider,"
                " external_company_id, access_token_ciphertext, refresh_token_ciphertext,"
                " key_version, access_token_expires_at, status, scopes, last_synced_at)"
                " VALUES (:cid, :oid, 'QUICKBOOKS', 'SWEEP-REALM', '\\x00'::bytea,"
                " '\\x00'::bytea, 1, now() + interval '1 hour', 'CONNECTED', '{}',"
                " now() - interval '10 days')"
            ),
            {"cid": str(uuid.uuid4()), "oid": organization_id},
        )
        connection.commit()
    engine.dispose()

    enqueued = sync_tasks.reconcile_connections()

    assert enqueued >= 1
    assert all(kw["forced_full"] is False for kw in calls), (
        "the sweep is incremental; a forced full pass on a timer would burn the"
        " provider's rate limit re-reading unchanged data"
    )


def test_a_recently_synced_connection_is_not_swept(
    client: Any, owner_context: dict[str, Any], stub_provider: Any, monkeypatch: Any
) -> None:
    from chase.workers import sync_tasks

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(sync_tasks.run_accounting_sync, "delay", lambda **kw: calls.append(kw))

    organization_id = owner_context["organization"]["id"]
    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO accounting_connections (id, organization_id, provider,"
                " external_company_id, access_token_ciphertext, refresh_token_ciphertext,"
                " key_version, access_token_expires_at, status, scopes, last_synced_at)"
                " VALUES (:cid, :oid, 'QUICKBOOKS', 'FRESH-REALM', '\\x00'::bytea,"
                " '\\x00'::bytea, 1, now() + interval '1 hour', 'CONNECTED', '{}', now())"
            ),
            {"cid": str(uuid.uuid4()), "oid": organization_id},
        )
        connection.commit()
    engine.dispose()

    sync_tasks.reconcile_connections()
    assert calls == [], "a connection synced moments ago needs no sweep"


def test_a_never_synced_connection_is_swept(
    client: Any, owner_context: dict[str, Any], stub_provider: Any, monkeypatch: Any
) -> None:
    """Its automatic first import may have been lost before it ran."""
    from chase.workers import sync_tasks

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(sync_tasks.run_accounting_sync, "delay", lambda **kw: calls.append(kw))

    organization_id = owner_context["organization"]["id"]
    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO accounting_connections (id, organization_id, provider,"
                " external_company_id, access_token_ciphertext, refresh_token_ciphertext,"
                " key_version, access_token_expires_at, status, scopes)"
                " VALUES (:cid, :oid, 'QUICKBOOKS', 'NEVER-REALM', '\\x00'::bytea,"
                " '\\x00'::bytea, 1, now() + interval '1 hour', 'CONNECTED', '{}')"
            ),
            {"cid": str(uuid.uuid4()), "oid": organization_id},
        )
        connection.commit()
    engine.dispose()

    sync_tasks.reconcile_connections()
    assert len(calls) == 1


def test_a_disconnected_connection_is_never_swept(
    client: Any, owner_context: dict[str, Any], stub_provider: Any, monkeypatch: Any
) -> None:
    """Calling a provider we were told to stop calling would be a real breach."""
    from chase.workers import sync_tasks

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(sync_tasks.run_accounting_sync, "delay", lambda **kw: calls.append(kw))

    organization_id = owner_context["organization"]["id"]
    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO accounting_connections (id, organization_id, provider,"
                " external_company_id, access_token_ciphertext, refresh_token_ciphertext,"
                " key_version, access_token_expires_at, status, scopes, last_synced_at)"
                " VALUES (:cid, :oid, 'QUICKBOOKS', 'GONE-REALM', '\\x00'::bytea,"
                " '\\x00'::bytea, 1, now() + interval '1 hour', 'DISCONNECTED', '{}',"
                " now() - interval '30 days')"
            ),
            {"cid": str(uuid.uuid4()), "oid": organization_id},
        )
        connection.commit()
    engine.dispose()

    sync_tasks.reconcile_connections()
    assert calls == []


def test_the_sweep_and_the_webhook_share_one_sync_path() -> None:
    """No second implementation to keep in step.

    Both enqueue `run_accounting_sync`, which is the same locked, checkpointed,
    idempotent path a manual sync uses.
    """
    import inspect

    from chase.workers import sync_tasks

    for task in (sync_tasks.process_quickbooks_event, sync_tasks.reconcile_connections):
        assert "run_accounting_sync" in inspect.getsource(task.run)


async def test_a_forced_manual_sync_still_works(
    client: Any, owner_context: dict[str, Any], stub_provider: Any
) -> None:
    await connect(client, owner_context["token"])
    set_job(str(job_rows()[0]["id"]), status="SUCCEEDED", finished_at=utc_now())

    response = await client.post(
        "/api/v1/integrations/accounting/sync",
        json={"full": True},
        headers=auth(owner_context["token"]),
    )
    assert response.status_code == 202
    assert response.json()["forced_full"] is True


# ---------------------------------------------------------------------------
# Isolation of the new field
# ---------------------------------------------------------------------------


async def test_another_org_never_sees_your_active_sync(
    client: Any, owner_context: dict[str, Any], make_token: Any, stub_provider: Any
) -> None:
    await connect(client, owner_context["token"])

    other = make_token(subject="user_sync_other", email="other.sync@example.com")
    created = await client.post(
        "/api/v1/organizations", json={"name": "Other Sync Co"}, headers=auth(other)
    )
    assert created.status_code == 201

    body = (await client.get("/api/v1/integrations", headers=auth(other))).json()
    assert body["accounting"] is None, "no connection, and therefore no job, leaks"
