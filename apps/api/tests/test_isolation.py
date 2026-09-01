"""Cross-organization isolation -- blocking for Phase 1 exit (SECURITY 3).

Two orgs with data; org A's token must not read, update, or act on org B's
resources. Every org-scoped endpoint is covered, and
``test_every_org_scoped_endpoint_is_covered`` fails if a new one is added
without an entry here -- so this suite cannot silently fall behind the API.

Note what "isolated" means at the boundary: a resource belonging to another
organization answers **404, never 403**. A 403 confirms the row exists and turns
UUIDs into an enumeration oracle.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

from tests.conftest import auth, invite, owner_engine
from tests.routes import org_scoped_routes

#: Every org-scoped route, and how this suite covers it.
#:
#: `cross_tenant` -- org A aims a request at one of org B's resource ids.
#: `scoped_listing` -- the route takes no id, so isolation means "A's listing
#:                     never contains B's rows".
COVERED_ROUTES: dict[str, str] = {
    "GET /api/v1/organizations/current": "scoped_listing",
    "PATCH /api/v1/organizations/current": "scoped_listing",
    "DELETE /api/v1/organizations/current": "scoped_listing",
    "GET /api/v1/organizations/current/onboarding": "scoped_listing",
    "GET /api/v1/memberships": "scoped_listing",
    "PATCH /api/v1/memberships/{membership_id}": "cross_tenant",
    "DELETE /api/v1/memberships/{membership_id}": "cross_tenant",
    "POST /api/v1/memberships/invitations": "scoped_listing",
    "GET /api/v1/memberships/invitations": "scoped_listing",
    "DELETE /api/v1/memberships/invitations/{invitation_id}": "cross_tenant",
    "GET /api/v1/audit-logs": "scoped_listing",
    # Phase 2. All three are scoped_listing: none takes a resource id, because
    # the connection is always the caller's own -- there is no client-supplied
    # connection or realm identifier anywhere in this surface.
    "GET /api/v1/integrations": "scoped_listing",
    "POST /api/v1/integrations/accounting/quickbooks/connect": "scoped_listing",
    "POST /api/v1/integrations/accounting/disconnect": "scoped_listing",
    "POST /api/v1/integrations/accounting/sync": "scoped_listing",
    "GET /api/v1/integrations/accounting/sync/history": "scoped_listing",
    # The only Phase 2 endpoint taking a resource id, so the only one that can
    # be aimed at another tenant's row.
    "GET /api/v1/integrations/accounting/sync/{job_id}": "cross_tenant",
    # Phase 3. The aggregates matter most here: a `GROUP BY` that lost its
    # org filter returns a cross-tenant total with no row to inspect and
    # notice is wrong, so they are covered as carefully as the id routes.
    "GET /api/v1/invoices": "scoped_listing",
    "GET /api/v1/invoices/summary": "scoped_listing",
    "GET /api/v1/invoices/aging": "scoped_listing",
    "GET /api/v1/invoices/{invoice_id}": "cross_tenant",
    "GET /api/v1/customers": "scoped_listing",
    "GET /api/v1/customers/{customer_id}": "cross_tenant",
    "GET /api/v1/customers/{customer_id}/invoices": "cross_tenant",
    "GET /api/v1/customers/{customer_id}/payments": "cross_tenant",
    "GET /api/v1/receivables/attention": "scoped_listing",
    # Phase 4. The recommendation routes carry more than a row id: a
    # recommendation embeds another organization's balance and days-overdue in
    # its stored fact blob, so a leak here discloses the ledger itself, not
    # merely the existence of a record.
    "GET /api/v1/recommendations": "scoped_listing",
    "GET /api/v1/recommendations/{recommendation_id}": "cross_tenant",
    "POST /api/v1/recommendations/{recommendation_id}/approve": "cross_tenant",
    "POST /api/v1/recommendations/{recommendation_id}/skip": "cross_tenant",
    "POST /api/v1/recommendations/{recommendation_id}/dismiss": "cross_tenant",
    # The invoice id is client-supplied, and this route can cost money -- one
    # org must not be able to spend another's AI budget.
    "POST /api/v1/recommendations/invoices/{invoice_id}/regenerate": "cross_tenant",
}


def test_every_org_scoped_endpoint_is_covered(app: Any) -> None:
    """The coverage assertion.

    Adding an org-scoped endpoint without adding it to ``COVERED_ROUTES`` fails
    here. Without this, the isolation suite would keep passing while covering a
    shrinking fraction of the API -- green, and less meaningful every sprint.
    """
    discovered = {route.label for route in org_scoped_routes(app)}
    missing = discovered - set(COVERED_ROUTES)
    stale = set(COVERED_ROUTES) - discovered

    assert not missing, (
        "org-scoped endpoints with no isolation coverage: "
        + ", ".join(sorted(missing))
        + " -- add each to COVERED_ROUTES and give it a case below"
    )
    assert not stale, "COVERED_ROUTES lists endpoints that no longer exist: " + ", ".join(
        sorted(stale)
    )


@pytest.fixture
async def two_orgs(client: Any, make_token: Any, planted_jwks: None) -> dict[str, Any]:
    """Two fully-populated organizations that know nothing about each other."""
    tokens = {}
    orgs = {}
    for label, subject, email, name in (
        ("a", "user_org_a_owner", "owner.a@example.com", "Org A"),
        ("b", "user_org_b_owner", "owner.b@example.com", "Org B"),
    ):
        token = make_token(subject=subject, email=email)
        created = await client.post(
            "/api/v1/organizations", json={"name": name}, headers=auth(token)
        )
        assert created.status_code == 201, created.text
        tokens[label] = token
        orgs[label] = created.json()

    invitation_b = await invite(client, tokens["b"], email="pending.b@example.com")

    members_b = (await client.get("/api/v1/memberships", headers=auth(tokens["b"]))).json()["data"]

    return {
        "token_a": tokens["a"],
        "token_b": tokens["b"],
        "org_a": orgs["a"],
        "org_b": orgs["b"],
        "membership_b": members_b[0],
        "invitation_b": invitation_b,
    }


# --- Cross-tenant id attacks -------------------------------------------------


async def test_cannot_change_a_role_in_another_org(client: Any, two_orgs: dict[str, Any]) -> None:
    response = await client.patch(
        f"/api/v1/memberships/{two_orgs['membership_b']['id']}",
        json={"role": "MEMBER"},
        headers=auth(two_orgs["token_a"]),
    )
    assert response.status_code == 404, "must be 404, never 403 -- no enumeration oracle"

    engine = owner_engine()
    with engine.connect() as connection:
        role = connection.execute(
            text("SELECT role FROM memberships WHERE id = :mid"),
            {"mid": two_orgs["membership_b"]["id"]},
        ).scalar_one()
    engine.dispose()
    assert role == "OWNER", "org B's membership must be untouched"


async def test_cannot_remove_a_member_of_another_org(client: Any, two_orgs: dict[str, Any]) -> None:
    response = await client.delete(
        f"/api/v1/memberships/{two_orgs['membership_b']['id']}",
        headers=auth(two_orgs["token_a"]),
    )
    assert response.status_code == 404

    engine = owner_engine()
    with engine.connect() as connection:
        still_there = connection.execute(
            text("SELECT count(*) FROM memberships WHERE id = :mid"),
            {"mid": two_orgs["membership_b"]["id"]},
        ).scalar_one()
    engine.dispose()
    assert still_there == 1


async def test_cannot_revoke_an_invitation_of_another_org(
    client: Any, two_orgs: dict[str, Any]
) -> None:
    response = await client.delete(
        f"/api/v1/memberships/invitations/{two_orgs['invitation_b']['id']}",
        headers=auth(two_orgs["token_a"]),
    )
    assert response.status_code == 404

    remaining = (
        await client.get("/api/v1/memberships/invitations", headers=auth(two_orgs["token_b"]))
    ).json()["data"]
    assert len(remaining) == 1


# --- Scoped listings ---------------------------------------------------------


async def test_organization_read_returns_only_your_own(
    client: Any, two_orgs: dict[str, Any]
) -> None:
    body = (
        await client.get("/api/v1/organizations/current", headers=auth(two_orgs["token_a"]))
    ).json()
    assert body["id"] == two_orgs["org_a"]["id"]
    assert body["name"] == "Org A"


async def test_organization_update_touches_only_your_own(
    client: Any, two_orgs: dict[str, Any]
) -> None:
    await client.patch(
        "/api/v1/organizations/current",
        json={"name": "Renamed By A"},
        headers=auth(two_orgs["token_a"]),
    )

    b = (
        await client.get("/api/v1/organizations/current", headers=auth(two_orgs["token_b"]))
    ).json()
    assert b["name"] == "Org B"


async def test_organization_delete_touches_only_your_own(
    client: Any, two_orgs: dict[str, Any]
) -> None:
    assert (
        await client.delete("/api/v1/organizations/current", headers=auth(two_orgs["token_a"]))
    ).status_code == 204

    engine = owner_engine()
    with engine.connect() as connection:
        deleted_b = connection.execute(
            text("SELECT deleted_at FROM organizations WHERE id = :oid"),
            {"oid": two_orgs["org_b"]["id"]},
        ).scalar_one()
    engine.dispose()
    assert deleted_b is None


async def test_onboarding_state_is_per_organization(client: Any, two_orgs: dict[str, Any]) -> None:
    for token in (two_orgs["token_a"], two_orgs["token_b"]):
        response = await client.get("/api/v1/organizations/current/onboarding", headers=auth(token))
        assert response.status_code == 200
        assert response.json()["organization_created"] is True


async def test_member_list_never_contains_another_orgs_members(
    client: Any, two_orgs: dict[str, Any]
) -> None:
    members_a = (await client.get("/api/v1/memberships", headers=auth(two_orgs["token_a"]))).json()[
        "data"
    ]

    assert len(members_a) == 1
    assert members_a[0]["user"]["email"] == "owner.a@example.com"
    assert two_orgs["membership_b"]["id"] not in {m["id"] for m in members_a}


async def test_invitation_list_never_contains_another_orgs_invitations(
    client: Any, two_orgs: dict[str, Any]
) -> None:
    listing = (
        await client.get("/api/v1/memberships/invitations", headers=auth(two_orgs["token_a"]))
    ).json()["data"]
    assert listing == []


async def test_creating_an_invitation_lands_in_your_own_org(
    client: Any, two_orgs: dict[str, Any]
) -> None:
    created = await invite(client, two_orgs["token_a"], email="new.a@example.com")

    engine = owner_engine()
    with engine.connect() as connection:
        organization_id = connection.execute(
            text("SELECT organization_id FROM invitations WHERE id = :iid"),
            {"iid": created["id"]},
        ).scalar_one()
    engine.dispose()

    assert str(organization_id) == two_orgs["org_a"]["id"]


async def test_audit_log_never_leaks_another_orgs_history(
    client: Any, two_orgs: dict[str, Any]
) -> None:
    logs_a = (await client.get("/api/v1/audit-logs", headers=auth(two_orgs["token_a"]))).json()[
        "data"
    ]

    engine = owner_engine()
    with engine.connect() as connection:
        b_ids = {
            str(row[0])
            for row in connection.execute(
                text("SELECT id FROM audit_logs WHERE organization_id = :oid"),
                {"oid": two_orgs["org_b"]["id"]},
            )
        }
    engine.dispose()

    assert b_ids, "org B must have audit history for this test to mean anything"
    assert not ({row["id"] for row in logs_a} & b_ids)


async def test_a_cursor_from_one_org_cannot_page_another(
    client: Any, two_orgs: dict[str, Any]
) -> None:
    """Even a legitimately-minted cursor grants nothing across a tenant boundary.

    The cursor is signed so it cannot be forged, but it is *not* the tenancy
    control -- it carries no organization. Replaying B's cursor against A's token
    still returns only A's rows.
    """
    page_b = (
        await client.get(
            "/api/v1/audit-logs", params={"limit": 1}, headers=auth(two_orgs["token_b"])
        )
    ).json()
    assert page_b["next_cursor"]

    page_a = (
        await client.get(
            "/api/v1/audit-logs",
            params={"limit": 50, "cursor": page_b["next_cursor"]},
            headers=auth(two_orgs["token_a"]),
        )
    ).json()

    engine = owner_engine()
    with engine.connect() as connection:
        b_ids = {
            str(row[0])
            for row in connection.execute(
                text("SELECT id FROM audit_logs WHERE organization_id = :oid"),
                {"oid": two_orgs["org_b"]["id"]},
            )
        }
    engine.dispose()

    assert not ({row["id"] for row in page_a["data"]} & b_ids)


async def test_a_tampered_cursor_is_rejected(client: Any, two_orgs: dict[str, Any]) -> None:
    response = await client.get(
        "/api/v1/audit-logs",
        params={"cursor": "eyJ0IjoiMjAyNi0wMS0wMSJ9.AAAAAAAAAAAAAAAAAAAAAA"},
        headers=auth(two_orgs["token_a"]),
    )
    assert response.status_code == 400


# --- Phase 2: integrations ---------------------------------------------------


async def test_integration_status_shows_only_your_own_connection(
    client: Any, two_orgs: dict[str, Any], monkeypatch: Any
) -> None:
    """Org A connects; org B must see nothing."""
    from urllib.parse import parse_qs, urlparse

    import chase.services.integration as integration_module
    from tests.test_integrations import StubProvider

    monkeypatch.setattr(
        integration_module, "get_accounting_provider", lambda *_a, **_k: StubProvider()
    )

    connect = await client.post(
        "/api/v1/integrations/accounting/quickbooks/connect",
        headers=auth(two_orgs["token_a"]),
    )
    state = parse_qs(urlparse(connect.json()["authorization_url"]).query)["state"][0]
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "iso-code", "state": state, "realmId": "ISO-REALM-A"},
        follow_redirects=False,
    )

    a_view = (await client.get("/api/v1/integrations", headers=auth(two_orgs["token_a"]))).json()
    b_view = (await client.get("/api/v1/integrations", headers=auth(two_orgs["token_b"]))).json()

    assert a_view["accounting"] is not None
    assert b_view["accounting"] is None, "org B must not see org A's connection"


async def test_org_b_cannot_disconnect_org_a_connection(
    client: Any, two_orgs: dict[str, Any], monkeypatch: Any
) -> None:
    """There is no connection id in this API, so B has nothing to aim at.

    The isolation here is structural rather than checked: disconnect resolves
    the caller's own connection, so B's request finds none and 404s while A's
    stays untouched.
    """
    from urllib.parse import parse_qs, urlparse

    import chase.services.integration as integration_module
    from tests.test_integrations import StubProvider

    monkeypatch.setattr(
        integration_module, "get_accounting_provider", lambda *_a, **_k: StubProvider()
    )

    connect = await client.post(
        "/api/v1/integrations/accounting/quickbooks/connect",
        headers=auth(two_orgs["token_a"]),
    )
    state = parse_qs(urlparse(connect.json()["authorization_url"]).query)["state"][0]
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "iso-code-2", "state": state, "realmId": "ISO-REALM-B"},
        follow_redirects=False,
    )

    response = await client.post(
        "/api/v1/integrations/accounting/disconnect", headers=auth(two_orgs["token_b"])
    )
    assert response.status_code == 404

    still_there = (
        await client.get("/api/v1/integrations", headers=auth(two_orgs["token_a"]))
    ).json()["accounting"]
    assert still_there is not None and still_there["status"] == "CONNECTED"


async def test_connect_is_scoped_to_the_calling_organization(
    client: Any, two_orgs: dict[str, Any], monkeypatch: Any
) -> None:
    """The state binds the caller's org; nothing in the request can change it."""
    import chase.services.integration as integration_module
    from tests.test_integrations import StubProvider

    monkeypatch.setattr(
        integration_module, "get_accounting_provider", lambda *_a, **_k: StubProvider()
    )

    response = await client.post(
        "/api/v1/integrations/accounting/quickbooks/connect",
        headers=auth(two_orgs["token_b"]),
    )
    assert response.status_code == 200

    logs_a = (await client.get("/api/v1/audit-logs", headers=auth(two_orgs["token_a"]))).json()[
        "data"
    ]
    assert not [r for r in logs_a if r["action"] == "integration.authorization_started"], (
        "org A must not see org B's authorization audit row"
    )


async def test_org_b_cannot_read_org_a_sync_job(
    client: Any, two_orgs: dict[str, Any], monkeypatch: Any
) -> None:
    """**404, never 403.** A 403 confirms the id exists.

    This is the one Phase 2 endpoint that takes a resource id, so it is the only
    one where a UUID could be aimed across a tenant boundary.
    """
    from urllib.parse import parse_qs, urlparse

    import chase.services.integration as integration_module
    from tests.test_integrations import StubProvider

    monkeypatch.setattr(
        integration_module, "get_accounting_provider", lambda *_a, **_k: StubProvider()
    )
    monkeypatch.setattr(
        "chase.api.v1.routers.integrations.run_accounting_sync.delay",
        lambda **_kw: None,
    )

    connect = await client.post(
        "/api/v1/integrations/accounting/quickbooks/connect",
        headers=auth(two_orgs["token_a"]),
    )
    state = parse_qs(urlparse(connect.json()["authorization_url"]).query)["state"][0]
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "sync-iso", "state": state, "realmId": "SYNC-ISO-REALM"},
        follow_redirects=False,
    )

    triggered = await client.post(
        "/api/v1/integrations/accounting/sync",
        json={"full": False},
        headers=auth(two_orgs["token_a"]),
    )
    assert triggered.status_code == 202, triggered.text
    job_id = triggered.json()["id"]

    # Org A can read its own job.
    assert (
        await client.get(
            f"/api/v1/integrations/accounting/sync/{job_id}",
            headers=auth(two_orgs["token_a"]),
        )
    ).status_code == 200

    # Org B cannot, and is told nothing about whether it exists.
    stolen = await client.get(
        f"/api/v1/integrations/accounting/sync/{job_id}", headers=auth(two_orgs["token_b"])
    )
    assert stolen.status_code == 404

    # ...and B's own history stays empty.
    history_b = (
        await client.get(
            "/api/v1/integrations/accounting/sync/history", headers=auth(two_orgs["token_b"])
        )
    ).json()
    assert history_b["data"] == []


# --- Phase 3: receivables ----------------------------------------------------


def seed_ledger(organization_id: str, *, tag: str, amount: str = "1000.00") -> dict[str, str]:
    """One customer, one overdue invoice, one payment -- as the owner role.

    Raw SQL rather than the sync pipeline: this suite is about isolation, and
    routing fixtures through OAuth would make these tests fail for reasons that
    have nothing to do with tenancy.
    """
    import uuid as _uuid

    customer_id = str(_uuid.uuid4())
    invoice_id = str(_uuid.uuid4())
    payment_id = str(_uuid.uuid4())

    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO customers (id, organization_id, provider, external_id, name,"
                " currency) VALUES (:cid, :oid, 'QUICKBOOKS', :ext, :name, 'USD')"
            ),
            {
                "cid": customer_id,
                "oid": organization_id,
                "ext": f"cust-{tag}",
                "name": f"Cust {tag}",
            },
        )
        connection.execute(
            text(
                "INSERT INTO invoices (id, organization_id, customer_id, provider, external_id,"
                " invoice_number, amount, balance, currency, issue_date, due_date, status)"
                " VALUES (:iid, :oid, :cid, 'QUICKBOOKS', :ext, :num, :amt, :amt, 'USD',"
                " CURRENT_DATE - 60, CURRENT_DATE - 30, 'OPEN')"
            ),
            {
                "iid": invoice_id,
                "oid": organization_id,
                "cid": customer_id,
                "ext": f"inv-{tag}",
                "num": f"INV-{tag}",
                "amt": amount,
            },
        )
        connection.execute(
            text(
                "INSERT INTO payments (id, organization_id, customer_id, invoice_id, provider,"
                " external_id, amount, currency, paid_at)"
                " VALUES (:pid, :oid, :cid, :iid, 'QUICKBOOKS', :ext, '10.00', 'USD', now())"
            ),
            {
                "pid": payment_id,
                "oid": organization_id,
                "cid": customer_id,
                "iid": invoice_id,
                "ext": f"pay-{tag}",
            },
        )
        connection.commit()
    engine.dispose()
    return {"customer_id": customer_id, "invoice_id": invoice_id, "payment_id": payment_id}


@pytest.fixture
def two_ledgers(two_orgs: dict[str, Any]) -> dict[str, Any]:
    """Both organizations hold real, differently-sized receivables."""
    return {
        **two_orgs,
        "a": seed_ledger(two_orgs["org_a"]["id"], tag="a", amount="1000.00"),
        "b": seed_ledger(two_orgs["org_b"]["id"], tag="b", amount="7777.00"),
    }


async def test_invoice_list_shows_only_your_own(client: Any, two_ledgers: dict[str, Any]) -> None:
    page_a = (await client.get("/api/v1/invoices", headers=auth(two_ledgers["token_a"]))).json()
    ids = {row["id"] for row in page_a["data"]}

    assert two_ledgers["a"]["invoice_id"] in ids
    assert two_ledgers["b"]["invoice_id"] not in ids, "org A must not see org B's invoices"


async def test_summary_never_totals_another_org(client: Any, two_ledgers: dict[str, Any]) -> None:
    """**The aggregate case.**

    A `GROUP BY` that lost its organization filter returns a plausible-looking
    total with no row to inspect and notice is wrong. Org A's outstanding must
    be exactly its own invoice, never the sum of both.
    """
    body = (
        await client.get("/api/v1/invoices/summary", headers=auth(two_ledgers["token_a"]))
    ).json()
    usd = next(row for row in body["currencies"] if row["currency"] == "USD")

    assert Decimal(usd["outstanding"]) == Decimal("1000.00")
    assert Decimal(usd["overdue"]) == Decimal("1000.00")
    assert Decimal(usd["outstanding"]) != Decimal("8777.00"), "cross-tenant sum leaked"


async def test_aging_never_totals_another_org(client: Any, two_ledgers: dict[str, Any]) -> None:
    body = (await client.get("/api/v1/invoices/aging", headers=auth(two_ledgers["token_a"]))).json()
    usd = next(row for row in body["currencies"] if row["currency"] == "USD")
    # Seeded 30 days past due, so it belongs to the first bucket.
    bucket = next(b for b in usd["buckets"] if b["bucket"] == "1_30")

    assert Decimal(bucket["amount"]) == Decimal("1000.00")
    assert bucket["count"] == 1


async def test_org_b_cannot_read_org_a_invoice(client: Any, two_ledgers: dict[str, Any]) -> None:
    stolen = await client.get(
        f"/api/v1/invoices/{two_ledgers['a']['invoice_id']}",
        headers=auth(two_ledgers["token_b"]),
    )
    assert stolen.status_code == 404, "must be 404, never 403 -- no enumeration oracle"


async def test_customer_list_shows_only_your_own(client: Any, two_ledgers: dict[str, Any]) -> None:
    page_a = (await client.get("/api/v1/customers", headers=auth(two_ledgers["token_a"]))).json()
    ids = {row["id"] for row in page_a["data"]}

    assert two_ledgers["a"]["customer_id"] in ids
    assert two_ledgers["b"]["customer_id"] not in ids


async def test_org_b_cannot_read_org_a_customer(client: Any, two_ledgers: dict[str, Any]) -> None:
    for suffix in ("", "/invoices", "/payments"):
        stolen = await client.get(
            f"/api/v1/customers/{two_ledgers['a']['customer_id']}{suffix}",
            headers=auth(two_ledgers["token_b"]),
        )
        assert stolen.status_code == 404, f"{suffix or '/'} leaked another org's customer"


async def test_attention_shows_only_your_own(client: Any, two_ledgers: dict[str, Any]) -> None:
    body = (
        await client.get("/api/v1/receivables/attention", headers=auth(two_ledgers["token_a"]))
    ).json()
    ids = {item["invoice"]["id"] for item in body["data"]}

    assert two_ledgers["a"]["invoice_id"] in ids
    assert two_ledgers["b"]["invoice_id"] not in ids


async def test_filtering_by_another_orgs_customer_is_404(
    client: Any, two_ledgers: dict[str, Any]
) -> None:
    """A customer id is client-supplied here, so it is an attack surface."""
    response = await client.get(
        "/api/v1/invoices",
        params={"customer_id": two_ledgers["b"]["customer_id"]},
        headers=auth(two_ledgers["token_a"]),
    )
    assert response.status_code == 404


# --- Phase 4: collection intelligence ----------------------------------------


def seed_recommendation(organization_id: str, ledger: dict[str, str], *, balance: str) -> str:
    """A pending recommendation carrying a fact blob, as the owner role.

    ``balance`` mirrors that organization's own seeded invoice, so each blob
    holds a figure unique to its tenant -- which is what lets the listing test
    assert the *other* org's number never appears.
    """
    import uuid as _uuid

    recommendation_id = str(_uuid.uuid4())
    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO ai_recommendations (id, organization_id, invoice_id, customer_id,"
                " action, urgency, tone, confidence, reason_codes, reason_summary, source,"
                " facts, fact_hash, allowed_actions, draft_subject, draft_body, guard_outcome,"
                " status) VALUES (:rid, :oid, :iid, :cid, 'SEND_PROFESSIONAL_REMINDER',"
                " 'MEDIUM', 'PROFESSIONAL', 0.820, '{INVOICE_OVERDUE}', 'Overdue.',"
                " 'POLICY_ONLY', CAST(:facts AS jsonb), :hash,"
                " '{NO_ACTION,SEND_PROFESSIONAL_REMINDER}', 'Invoice INV', 'Body',"
                " 'PASSED', 'PENDING_REVIEW')"
            ),
            {
                "rid": recommendation_id,
                "oid": organization_id,
                "iid": ledger["invoice_id"],
                "cid": ledger["customer_id"],
                "facts": ('{"invoice": {"days_overdue": 30, "balance": "' + balance + '"}}'),
                "hash": f"hash-{organization_id[:8]}",
            },
        )
        connection.commit()
    engine.dispose()
    return recommendation_id


@pytest.fixture
def two_action_centers(two_ledgers: dict[str, Any]) -> dict[str, Any]:
    return {
        **two_ledgers,
        "recommendation_a": seed_recommendation(
            two_ledgers["org_a"]["id"], two_ledgers["a"], balance="1000.00"
        ),
        "recommendation_b": seed_recommendation(
            two_ledgers["org_b"]["id"], two_ledgers["b"], balance="7777.00"
        ),
    }


async def test_action_center_shows_only_your_own(
    client: Any, two_action_centers: dict[str, Any]
) -> None:
    body = (
        await client.get("/api/v1/recommendations", headers=auth(two_action_centers["token_a"]))
    ).json()
    ids = {item["id"] for item in body["data"]}

    assert two_action_centers["recommendation_a"] in ids
    assert two_action_centers["recommendation_b"] not in ids
    # The evidence blob is the real payload here: org B's balance must not
    # appear anywhere in org A's response.
    assert "7777.00" not in str(body), "another org's balance leaked through the fact blob"


async def test_org_b_cannot_read_org_a_recommendation(
    client: Any, two_action_centers: dict[str, Any]
) -> None:
    stolen = await client.get(
        f"/api/v1/recommendations/{two_action_centers['recommendation_a']}",
        headers=auth(two_action_centers["token_b"]),
    )
    assert stolen.status_code == 404, "must be 404, never 403 -- no enumeration oracle"


async def test_org_b_cannot_approve_org_a_recommendation(
    client: Any, two_action_centers: dict[str, Any]
) -> None:
    """The most consequential cross-tenant write available in this phase."""
    stolen = await client.post(
        f"/api/v1/recommendations/{two_action_centers['recommendation_a']}/approve",
        json={},
        headers=auth(two_action_centers["token_b"]),
    )
    assert stolen.status_code == 404

    engine = owner_engine()
    with engine.connect() as connection:
        status = connection.execute(
            text("SELECT status FROM ai_recommendations WHERE id = :rid"),
            {"rid": two_action_centers["recommendation_a"]},
        ).scalar_one()
        actions = connection.execute(text("SELECT count(*) FROM collection_actions")).scalar_one()
    engine.dispose()

    assert status == "PENDING_REVIEW", "org A's recommendation must be untouched"
    assert actions == 0, "no collection action may exist for a cross-tenant approval"


@pytest.mark.parametrize("route", ["skip", "dismiss"])
async def test_org_b_cannot_resolve_org_a_recommendation(
    client: Any, two_action_centers: dict[str, Any], route: str
) -> None:
    stolen = await client.post(
        f"/api/v1/recommendations/{two_action_centers['recommendation_a']}/{route}",
        headers=auth(two_action_centers["token_b"]),
    )
    assert stolen.status_code == 404

    engine = owner_engine()
    with engine.connect() as connection:
        status = connection.execute(
            text("SELECT status FROM ai_recommendations WHERE id = :rid"),
            {"rid": two_action_centers["recommendation_a"]},
        ).scalar_one()
    engine.dispose()
    assert status == "PENDING_REVIEW"


async def test_org_b_cannot_spend_org_a_budget_by_regenerating(
    client: Any, two_ledgers: dict[str, Any]
) -> None:
    """Regeneration is the one route that can cost money.

    Aimed at another tenant's invoice it must 404 at the ownership check, before
    the AI-enabled check -- otherwise the response distinguishes "not yours"
    from "AI is off", which is an enumeration oracle for invoice ids.
    """
    stolen = await client.post(
        f"/api/v1/recommendations/invoices/{two_ledgers['a']['invoice_id']}/regenerate",
        headers=auth(two_ledgers["token_b"]),
    )
    assert stolen.status_code == 404
