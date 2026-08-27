"""QuickBooks connection: OAuth state binding, realm binding, token storage.

The most security-critical tests in Phase 2 are here. The Redis-bound single-use
`state` is the entire CSRF defence for the callback, and the callback is the one
endpoint in this API reachable by a browser redirect from a third party.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.exceptions import InvalidTag
from sqlalchemy import text

from chase.core.clock import utc_now
from chase.core.crypto import decrypt_token, token_aad
from chase.models.enums import AccountingProviderName
from chase.providers.accounting.base import ProviderTokens
from tests.conftest import auth, owner_engine


class StubProvider:
    """A provider that never touches the network.

    CI must not depend on Intuit being up -- a suite that fails during a vendor
    incident teaches everyone to ignore it.
    """

    name = AccountingProviderName.QUICKBOOKS

    def __init__(self, *, realm: str = "9130347", fail_exchange: bool = False) -> None:
        self.realm = realm
        self.fail_exchange = fail_exchange
        self.revoked: list[str] = []

    def authorization_url(self, state: str, code_challenge: str) -> str:
        return f"https://appcenter.intuit.com/connect/oauth2?state={state}"

    async def exchange_code(self, code: str, realm_id: str) -> ProviderTokens:
        if self.fail_exchange:
            from chase.providers.accounting.base import ProviderAuthError

            raise ProviderAuthError("rejected")
        return ProviderTokens(
            access_token=f"access-{code}",
            refresh_token=f"refresh-{code}",
            access_token_expires_at=utc_now() + timedelta(hours=1),
            refresh_token_expires_at=utc_now() + timedelta(days=100),
            scopes=("com.intuit.quickbooks.accounting",),
        )

    async def refresh_tokens(self, refresh_token: str) -> ProviderTokens:
        return ProviderTokens(
            access_token="access-refreshed",
            refresh_token="refresh-rotated",
            access_token_expires_at=utc_now() + timedelta(hours=1),
        )

    async def revoke(self, refresh_token: str) -> None:
        self.revoked.append(refresh_token)


@pytest.fixture
def stub_provider(monkeypatch: pytest.MonkeyPatch) -> StubProvider:
    provider = StubProvider()
    import chase.services.integration as integration_module

    monkeypatch.setattr(integration_module, "get_accounting_provider", lambda *_a, **_k: provider)
    return provider


async def connect_url(client: Any, token: str) -> str:
    response = await client.post(
        "/api/v1/integrations/accounting/quickbooks/connect", headers=auth(token)
    )
    assert response.status_code == 200, response.text
    return str(response.json()["authorization_url"])


def state_from(url: str) -> str:
    return parse_qs(urlparse(url).query)["state"][0]


# ---------------------------------------------------------------------------
# Connect
# ---------------------------------------------------------------------------


async def test_connect_returns_an_authorization_url_and_audits(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    url = await connect_url(client, owner_context["token"])
    assert url.startswith("https://appcenter.intuit.com/connect/oauth2")

    logs = (await client.get("/api/v1/audit-logs", headers=auth(owner_context["token"]))).json()[
        "data"
    ]
    assert any(row["action"] == "integration.authorization_started" for row in logs)


async def test_a_member_cannot_start_a_connection(
    client: Any, owner_context: dict[str, Any], make_token: Any, stub_provider: StubProvider
) -> None:
    """Connecting a ledger is an ADMIN capability (API 1.4)."""
    from tests.conftest import join_as

    member = await join_as(
        client,
        owner_context["token"],
        make_token,
        email="qbmember@example.com",
        subject="user_qbmember",
        role="MEMBER",
    )
    response = await client.post(
        "/api/v1/integrations/accounting/quickbooks/connect", headers=auth(member)
    )
    assert response.status_code == 403


async def test_status_is_empty_before_connecting(
    client: Any, owner_context: dict[str, Any]
) -> None:
    body = (await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))).json()
    assert body["accounting"] is None
    assert body["email"] is None, "Gmail is Phase 5; the field exists but stays null"


# ---------------------------------------------------------------------------
# The OAuth state binding -- the CSRF defence
# ---------------------------------------------------------------------------


async def test_callback_completes_the_connection_and_binds_the_realm(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    state = state_from(await connect_url(client, owner_context["token"]))

    response = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "auth-code-1", "state": state, "realmId": "9130347"},
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert response.headers["location"].endswith("?status=connected")

    body = (await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))).json()[
        "accounting"
    ]
    assert body["status"] == "CONNECTED"
    assert body["counts"] == {"customers": 0, "invoices": 0, "payments": 0}


async def test_a_replayed_callback_is_rejected(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    """**The CSRF control.** State is consumed with GETDEL -- single use.

    A replay window between reading and deleting is exactly what an attacker
    races, which is why it is one atomic command rather than two.
    """
    state = state_from(await connect_url(client, owner_context["token"]))
    params = {"code": "auth-code-1", "state": state, "realmId": "9130347"}

    first = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params=params,
        follow_redirects=False,
    )
    assert first.headers["location"].endswith("?status=connected")

    replay = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params=params,
        follow_redirects=False,
    )
    assert replay.headers["location"].endswith("?status=expired")


async def test_an_unknown_state_is_rejected(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    """The confused-deputy case: an attacker's code with a state we never minted."""
    response = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={
            "code": "attacker-code",
            "state": "a-state-we-never-issued",
            "realmId": "7777777",
        },
        follow_redirects=False,
    )
    assert response.headers["location"].endswith("?status=expired")

    engine = owner_engine()
    with engine.connect() as connection:
        count = connection.execute(text("SELECT count(*) FROM accounting_connections")).scalar_one()
    engine.dispose()
    assert count == 0, "an unbound callback must not create a connection"


async def test_a_callback_missing_parameters_creates_nothing(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    response = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"state": "whatever"},
        follow_redirects=False,
    )
    assert response.headers["location"].endswith("?status=invalid")


async def test_a_declined_consent_lands_the_user_on_a_page(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    """The user said no at Intuit. That is not our error and not a 500."""
    response = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"error": "access_denied", "state": "x"},
        follow_redirects=False,
    )
    assert response.headers["location"].endswith("?status=declined")


# ---------------------------------------------------------------------------
# Token storage
# ---------------------------------------------------------------------------


async def test_tokens_are_stored_encrypted_never_in_plaintext(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    """A database dump alone must yield no usable provider access (SECURITY 4)."""
    state = state_from(await connect_url(client, owner_context["token"]))
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "secret-code", "state": state, "realmId": "9130347"},
        follow_redirects=False,
    )

    engine = owner_engine()
    with engine.connect() as connection:
        row = (
            connection.execute(
                text(
                    "SELECT id, organization_id, provider, access_token_ciphertext, "
                    "refresh_token_ciphertext FROM accounting_connections"
                )
            )
            .mappings()
            .one()
        )
    engine.dispose()

    access_blob = bytes(row["access_token_ciphertext"])
    refresh_blob = bytes(row["refresh_token_ciphertext"])

    assert b"access-secret-code" not in access_blob
    assert b"refresh-secret-code" not in refresh_blob
    assert len(access_blob) > 12, "must carry a nonce plus ciphertext plus tag"

    # ...and it decrypts back under the right AAD.
    from chase.config import get_settings

    key = get_settings().encryption_key_bytes()
    aad = token_aad(row["organization_id"], "QUICKBOOKS", row["id"])
    assert decrypt_token(access_blob, key, aad) == "access-secret-code"
    assert decrypt_token(refresh_blob, key, aad) == "refresh-secret-code"


async def test_a_token_row_copied_to_another_organization_will_not_decrypt(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    """**Exit criterion.** Tenant isolation enforced by cryptography, not a WHERE.

    AAD binds ciphertext to {organization, provider, connection}. A row moved
    between tenants by a bug, a bad migration, or an attacker with write access
    fails to decrypt rather than working.
    """
    state = state_from(await connect_url(client, owner_context["token"]))
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "bound-code", "state": state, "realmId": "9130347"},
        follow_redirects=False,
    )

    engine = owner_engine()
    with engine.connect() as connection:
        row = (
            connection.execute(
                text("SELECT id, access_token_ciphertext FROM accounting_connections")
            )
            .mappings()
            .one()
        )
    engine.dispose()

    from chase.config import get_settings

    key = get_settings().encryption_key_bytes()
    foreign_aad = token_aad(uuid.uuid4(), "QUICKBOOKS", row["id"])

    # InvalidTag specifically, not any exception: it is the AES-GCM
    # authentication tag refusing the wrong AAD. A ValueError or a KeyError here
    # would mean the test passed for a reason that has nothing to do with the
    # cryptographic binding it exists to prove.
    with pytest.raises(InvalidTag):
        decrypt_token(bytes(row["access_token_ciphertext"]), key, foreign_aad)


# ---------------------------------------------------------------------------
# Realm binding
# ---------------------------------------------------------------------------


async def test_a_second_organization_cannot_connect_the_same_realm(
    client: Any, owner_context: dict[str, Any], make_token: Any, stub_provider: StubProvider
) -> None:
    """**Exit criterion.** The cross-tenant guard no RLS policy could provide.

    Two Chase organizations bound to one QuickBooks company would each
    legitimately own their rows, so isolation would never fire -- the leak
    happens upstream of every other control.
    """
    state = state_from(await connect_url(client, owner_context["token"]))
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "code-a", "state": state, "realmId": "SHARED-REALM"},
        follow_redirects=False,
    )

    other = make_token(subject="user_other_org", email="other@example.com")
    created = await client.post(
        "/api/v1/organizations", json={"name": "Other Co"}, headers=auth(other)
    )
    assert created.status_code == 201

    other_state = state_from(await connect_url(client, other))
    response = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "code-b", "state": other_state, "realmId": "SHARED-REALM"},
        follow_redirects=False,
    )
    assert response.headers["location"].endswith("?status=already_connected")

    engine = owner_engine()
    with engine.connect() as connection:
        connected = connection.execute(
            text(
                "SELECT count(*) FROM accounting_connections "
                "WHERE external_company_id = 'SHARED-REALM' AND status = 'CONNECTED'"
            )
        ).scalar_one()
    engine.dispose()
    assert connected == 1


async def test_connecting_twice_from_one_org_is_refused(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    state = state_from(await connect_url(client, owner_context["token"]))
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "code-1", "state": state, "realmId": "9130347"},
        follow_redirects=False,
    )

    response = await client.post(
        "/api/v1/integrations/accounting/quickbooks/connect",
        headers=auth(owner_context["token"]),
    )
    assert response.status_code == 409


# ---------------------------------------------------------------------------
# Disconnect
# ---------------------------------------------------------------------------


async def test_disconnect_revokes_upstream_and_audits(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    state = state_from(await connect_url(client, owner_context["token"]))
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "code-x", "state": state, "realmId": "9130347"},
        follow_redirects=False,
    )

    response = await client.post(
        "/api/v1/integrations/accounting/disconnect", headers=auth(owner_context["token"])
    )
    assert response.status_code == 204
    assert stub_provider.revoked == ["refresh-code-x"], "must revoke upstream, not just locally"

    body = (await client.get("/api/v1/integrations", headers=auth(owner_context["token"]))).json()
    assert body["accounting"] is None

    logs = (await client.get("/api/v1/audit-logs", headers=auth(owner_context["token"]))).json()[
        "data"
    ]
    assert any(row["action"] == "integration.disconnected" for row in logs)


async def test_disconnect_succeeds_even_when_the_provider_is_unreachable(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider, monkeypatch: Any
) -> None:
    """The user asked to disconnect. A third party being down must not block it."""
    state = state_from(await connect_url(client, owner_context["token"]))
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "code-y", "state": state, "realmId": "9130347"},
        follow_redirects=False,
    )

    async def explode(_refresh: str) -> None:
        raise RuntimeError("intuit is down")

    monkeypatch.setattr(stub_provider, "revoke", explode)

    response = await client.post(
        "/api/v1/integrations/accounting/disconnect", headers=auth(owner_context["token"])
    )
    assert response.status_code == 204


async def test_disconnecting_when_not_connected_is_404(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    response = await client.post(
        "/api/v1/integrations/accounting/disconnect", headers=auth(owner_context["token"])
    )
    assert response.status_code == 404


async def test_reconnecting_after_disconnect_is_allowed(
    client: Any, owner_context: dict[str, Any], stub_provider: StubProvider
) -> None:
    """The one-live-connection index is partial so a reconnect is possible."""
    state = state_from(await connect_url(client, owner_context["token"]))
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "code-1", "state": state, "realmId": "9130347"},
        follow_redirects=False,
    )
    await client.post(
        "/api/v1/integrations/accounting/disconnect", headers=auth(owner_context["token"])
    )

    again = state_from(await connect_url(client, owner_context["token"]))
    response = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "code-2", "state": again, "realmId": "9130347"},
        follow_redirects=False,
    )
    assert response.headers["location"].endswith("?status=connected")


# ---------------------------------------------------------------------------
# Sync jobs -- one row per sync, enqueued exactly once (F1, F4)
# ---------------------------------------------------------------------------


def sync_job_rows() -> list[dict[str, Any]]:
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


def sync_enqueues(enqueued: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    return [kwargs for name, kwargs in enqueued if name == "run_accounting_sync"]


async def connect(client: Any, token: str, *, code: str = "code-1", realm: str = "9130347") -> None:
    state = state_from(await connect_url(client, token))
    response = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": code, "state": state, "realmId": realm},
        follow_redirects=False,
    )
    assert response.headers["location"].endswith("?status=connected")


async def test_triggering_a_sync_hands_the_worker_the_job_the_client_polls(
    client: Any,
    owner_context: dict[str, Any],
    stub_provider: StubProvider,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    """**The F1 regression, at the seam where it was introduced.**

    The id in the response, the id in the database, and the id handed to the
    worker have to be one id. When they were not, the browser polled a row that
    stayed QUEUED at 0 records for as long as anyone watched it.
    """
    await connect(client, owner_context["token"])
    # Connecting starts the first import (F4); this test is about the next one.
    before = {row["id"] for row in sync_job_rows()}
    enqueued.clear()

    response = await client.post(
        "/api/v1/integrations/accounting/sync",
        json={"full": False},
        headers=auth(owner_context["token"]),
    )
    assert response.status_code == 202
    returned = response.json()["id"]

    created = [row for row in sync_job_rows() if row["id"] not in before]
    assert len(created) == 1, "one sync, one job row"
    assert str(created[0]["id"]) == returned

    jobs = sync_enqueues(enqueued)
    assert len(jobs) == 1
    assert jobs[0]["job_id"] == returned, "the worker must be told which job to execute"
    assert jobs[0]["organization_id"] == owner_context["organization"]["id"]


async def test_the_polled_endpoint_returns_the_enqueued_job(
    client: Any,
    owner_context: dict[str, Any],
    stub_provider: StubProvider,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    """`GET /sync/{id}` must resolve the very id the task was given."""
    await connect(client, owner_context["token"])
    enqueued.clear()

    started = (
        await client.post(
            "/api/v1/integrations/accounting/sync",
            json={"full": False},
            headers=auth(owner_context["token"]),
        )
    ).json()

    polled = await client.get(
        f"/api/v1/integrations/accounting/sync/{sync_enqueues(enqueued)[0]['job_id']}",
        headers=auth(owner_context["token"]),
    )
    assert polled.status_code == 200
    assert polled.json()["id"] == started["id"]
    assert polled.json()["status"] == "QUEUED"


async def test_connecting_starts_the_first_import_exactly_once(
    client: Any,
    owner_context: dict[str, Any],
    stub_provider: StubProvider,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    """**F4.** The screen says "Your first import has started" -- so it must have.

    A freshly connected ledger showing zero invoices is indistinguishable from a
    broken integration, and waiting for the user to find "Sync now" is not a
    first-run experience.
    """
    await connect(client, owner_context["token"])

    rows = sync_job_rows()
    assert len(rows) == 1, "exactly one initial import"
    assert rows[0]["status"] == "QUEUED"
    assert rows[0]["forced_full"] is True, "a never-synced connection has no deltas to read"

    jobs = sync_enqueues(enqueued)
    assert len(jobs) == 1
    assert jobs[0]["job_id"] == str(rows[0]["id"])
    assert jobs[0]["forced_full"] is True


async def test_a_replayed_callback_cannot_enqueue_a_second_initial_sync(
    client: Any,
    owner_context: dict[str, Any],
    stub_provider: StubProvider,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    """**F4.** The single-use state is the first guard; this proves it holds.

    Two initial imports would not corrupt the ledger -- every write is an
    idempotent upsert -- but they would double the load on a rate-limited API
    and put a second job in a history the user reads as a record of what ran.
    """
    state = state_from(await connect_url(client, owner_context["token"]))
    params = {"code": "code-1", "state": state, "realmId": "9130347"}

    first = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params=params,
        follow_redirects=False,
    )
    assert first.headers["location"].endswith("?status=connected")

    for _ in range(3):
        replay = await client.get(
            "/api/v1/integrations/accounting/quickbooks/callback",
            params=params,
            follow_redirects=False,
        )
        assert replay.headers["location"].endswith("?status=expired")

    assert len(sync_enqueues(enqueued)) == 1
    assert len(sync_job_rows()) == 1


async def test_a_failed_callback_enqueues_nothing(
    client: Any,
    owner_context: dict[str, Any],
    stub_provider: StubProvider,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    """No connection, no import. The enqueue must sit behind the commit."""
    stub_provider.fail_exchange = True
    state = state_from(await connect_url(client, owner_context["token"]))

    response = await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "bad-code", "state": state, "realmId": "9130347"},
        follow_redirects=False,
    )
    assert response.headers["location"].endswith("?status=failed")
    assert sync_enqueues(enqueued) == []
    assert sync_job_rows() == []


async def test_an_import_already_in_flight_blocks_a_second_initial_enqueue(
    client: Any,
    owner_context: dict[str, Any],
    stub_provider: StubProvider,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    """The guard behind the single-use state, tested on its own terms.

    A retried callback that somehow got past the state check must still find the
    running import and decline to start a second one.
    """
    from chase.db.session import async_session_context, set_organization_scope_async
    from chase.repositories.sync_jobs import SyncJobRepository

    await connect(client, owner_context["token"])
    row = sync_job_rows()[0]
    organization_id = uuid.UUID(owner_context["organization"]["id"])

    async def active() -> Any:
        async with async_session_context() as session:
            await set_organization_scope_async(session, organization_id)
            return await SyncJobRepository(session).active_for_connection(
                organization_id, connection_id=row["connection_id"]
            )

    found = await active()
    assert found is not None and found.id == row["id"], "the queued import is active"

    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text("UPDATE sync_jobs SET status = 'SUCCEEDED' WHERE id = :jid"),
            {"jid": row["id"]},
        )
        connection.commit()
    engine.dispose()

    assert await active() is None, "a finished import no longer blocks the next one"
