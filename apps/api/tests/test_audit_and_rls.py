"""Audit coverage, append-only enforcement, and row-level security, proven live.

Every claim in this module is one that a document can assert and only a database
can settle.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DataError, ProgrammingError

from tests.conftest import TEST_DB_NAME, auth, invite, join_as, owner_engine
from tests.routes import iter_routes

APP_DSN = f"postgresql+psycopg://chase_app:chase_app@localhost:5432/{TEST_DB_NAME}"

MUTATING_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})

#: Mutating routes that deliberately write no audit row, each with its reason.
#: An entry here is a reviewable decision, not an omission.
AUDIT_EXEMPT: dict[str, str] = {
    "POST /api/v1/webhooks/clerk": (
        "enqueue-only; the worker writes the audit row once the event is applied"
    ),
    "POST /api/v1/integrations/accounting/sync": (
        "enqueue-only; the worker writes sync.completed once data has actually "
        "been imported. Auditing the request would record an intent, not an event"
    ),
    "POST /api/v1/webhooks/quickbooks": (
        "enqueue-only and signature-authenticated; the sync the worker triggers "
        "writes sync.completed once authoritative data has actually been re-fetched"
    ),
    "POST /api/v1/recommendations/invoices/{invoice_id}/regenerate": (
        "enqueue-only; the request expresses an intent to re-decide, and the "
        "recommendation it produces is itself the durable record of what was "
        "decided. Auditing the click would log an intent, not an event"
    ),
}


# ---------------------------------------------------------------------------
# Audit coverage
# ---------------------------------------------------------------------------


def test_every_mutating_route_is_accounted_for(app: Any) -> None:
    """Enumerates mutating routes and fails on any not covered or exempted."""
    covered = set(EXPECTED_AUDIT_ACTIONS)
    mutating = {route.label for route in iter_routes(app) if route.methods & MUTATING_METHODS}

    unaccounted = mutating - covered - set(AUDIT_EXEMPT)
    assert not unaccounted, (
        "mutating endpoints with no audit assertion: "
        + ", ".join(sorted(unaccounted))
        + " -- add the expected action to EXPECTED_AUDIT_ACTIONS, or exempt it "
        "in AUDIT_EXEMPT with a reason"
    )

    stale = covered - mutating
    assert not stale, "EXPECTED_AUDIT_ACTIONS names routes that no longer exist: " + ", ".join(
        sorted(stale)
    )


#: route label -> the audit action it must write.
EXPECTED_AUDIT_ACTIONS: dict[str, str] = {
    "POST /api/v1/organizations": "organization.created",
    "PATCH /api/v1/organizations/current": "organization.settings_updated",
    "DELETE /api/v1/organizations/current": "organization.deletion_scheduled",
    "POST /api/v1/memberships/invitations": "invitation.created",
    "DELETE /api/v1/memberships/invitations/{invitation_id}": "invitation.revoked",
    "POST /api/v1/memberships/invitations/accept": "invitation.accepted",
    "PATCH /api/v1/memberships/{membership_id}": "membership.role_changed",
    "DELETE /api/v1/memberships/{membership_id}": "membership.removed",
    # Phase 2.
    "POST /api/v1/integrations/accounting/quickbooks/connect": (
        "integration.authorization_started"
    ),
    "POST /api/v1/integrations/accounting/disconnect": "integration.disconnected",
    # Phase 4. Approving is the moment an AI proposal becomes a human decision,
    # which is precisely the kind of event an audit log exists for -- it records
    # who accepted what, and whether they edited it first.
    "POST /api/v1/recommendations/{recommendation_id}/approve": "collection_action.approved",
    "POST /api/v1/recommendations/{recommendation_id}/skip": "recommendation.skipped",
    "POST /api/v1/recommendations/{recommendation_id}/dismiss": "recommendation.dismissed",
}


def seed_recommendation_for_audit(organization_id: str) -> list[str]:
    """One customer, one invoice, and three pending recommendations.

    Three because approve, skip, and dismiss each resolve the row they act on --
    one recommendation cannot exercise all three, and the partial unique index
    permits only one live recommendation per invoice, so each gets its own.
    """
    import uuid as _uuid

    customer_id = str(_uuid.uuid4())
    recommendation_ids: list[str] = []

    engine = owner_engine()
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO customers (id, organization_id, provider, external_id, name,"
                " currency) VALUES (:cid, :oid, 'QUICKBOOKS', 'cust-audit', 'Audit Co', 'USD')"
            ),
            {"cid": customer_id, "oid": organization_id},
        )
        for index in range(3):
            invoice_id = str(_uuid.uuid4())
            recommendation_id = str(_uuid.uuid4())
            connection.execute(
                text(
                    "INSERT INTO invoices (id, organization_id, customer_id, provider,"
                    " external_id, invoice_number, amount, balance, currency, issue_date,"
                    " due_date, status) VALUES (:iid, :oid, :cid, 'QUICKBOOKS', :ext, :num,"
                    " '500.00', '500.00', 'USD', CURRENT_DATE - 60, CURRENT_DATE - 30,"
                    " 'OPEN')"
                ),
                {
                    "iid": invoice_id,
                    "oid": organization_id,
                    "cid": customer_id,
                    "ext": f"inv-audit-{index}",
                    "num": f"AUDIT-{index}",
                },
            )
            connection.execute(
                text(
                    "INSERT INTO ai_recommendations (id, organization_id, invoice_id,"
                    " customer_id, action, urgency, tone, confidence, reason_codes,"
                    " reason_summary, source, facts, fact_hash, allowed_actions,"
                    " draft_subject, draft_body, guard_outcome, status)"
                    " VALUES (:rid, :oid, :iid, :cid, 'SEND_PROFESSIONAL_REMINDER', 'MEDIUM',"
                    " 'PROFESSIONAL', 0.820, '{INVOICE_OVERDUE}', 'Overdue.', 'POLICY_ONLY',"
                    " '{}'::jsonb, :hash, '{NO_ACTION,SEND_PROFESSIONAL_REMINDER}',"
                    " 'Invoice AUDIT', 'Body', 'PASSED', 'PENDING_REVIEW')"
                ),
                {
                    "rid": recommendation_id,
                    "oid": organization_id,
                    "iid": invoice_id,
                    "cid": customer_id,
                    "hash": f"hash-audit-{index}",
                },
            )
            recommendation_ids.append(recommendation_id)
        connection.commit()
    engine.dispose()
    return recommendation_ids


async def test_all_expected_audit_actions_are_written(
    client: Any, owner_context: dict[str, Any], make_token: Any, monkeypatch: Any
) -> None:
    """Drive every mutating endpoint once, then assert each action appears."""
    token = owner_context["token"]

    # Phase 2: connect and disconnect. Stubbed so CI never depends on Intuit
    # being reachable -- a suite that fails during a vendor incident is a suite
    # people learn to ignore.
    from tests.test_integrations import StubProvider

    stub = StubProvider()
    import chase.services.integration as integration_module

    monkeypatch.setattr(integration_module, "get_accounting_provider", lambda *_a, **_k: stub)

    connect = await client.post(
        "/api/v1/integrations/accounting/quickbooks/connect", headers=auth(token)
    )
    assert connect.status_code == 200, connect.text

    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(connect.json()["authorization_url"]).query)["state"][0]
    await client.get(
        "/api/v1/integrations/accounting/quickbooks/callback",
        params={"code": "audit-code", "state": state, "realmId": "9130347"},
        follow_redirects=False,
    )
    await client.post("/api/v1/integrations/accounting/disconnect", headers=auth(token))

    await client.patch(
        "/api/v1/organizations/current",
        json={"name": "Audited Co"},
        headers=auth(token),
    )

    revoked = await invite(client, token, email="revoke.me@example.com")
    await client.delete(f"/api/v1/memberships/invitations/{revoked['id']}", headers=auth(token))

    await join_as(
        client, token, make_token, email="promoted@example.com", subject="user_prom", role="MEMBER"
    )

    members = (await client.get("/api/v1/memberships", headers=auth(token))).json()["data"]
    target = next(m for m in members if m["user"]["email"] == "promoted@example.com")

    await client.patch(
        f"/api/v1/memberships/{target['id']}", json={"role": "ADMIN"}, headers=auth(token)
    )
    await client.delete(f"/api/v1/memberships/{target['id']}", headers=auth(token))

    # Phase 4: approve, skip, dismiss. Seeded directly rather than generated --
    # this suite is about audit coverage, and routing through a model would make
    # it fail for reasons that have nothing to do with auditing.
    approve_id, skip_id, dismiss_id = seed_recommendation_for_audit(
        owner_context["organization"]["id"]
    )
    approved = await client.post(
        f"/api/v1/recommendations/{approve_id}/approve", json={}, headers=auth(token)
    )
    assert approved.status_code == 201, approved.text
    await client.post(f"/api/v1/recommendations/{skip_id}/skip", headers=auth(token))
    await client.post(f"/api/v1/recommendations/{dismiss_id}/dismiss", headers=auth(token))

    await client.delete("/api/v1/organizations/current", headers=auth(token))

    engine = owner_engine()
    with engine.connect() as connection:
        actions = {
            row[0] for row in connection.execute(text("SELECT DISTINCT action FROM audit_logs"))
        }
    engine.dispose()

    missing = set(EXPECTED_AUDIT_ACTIONS.values()) - actions
    assert not missing, f"no audit row written for: {sorted(missing)}"


async def test_audit_rows_carry_the_request_id_and_actor(
    client: Any, owner_context: dict[str, Any]
) -> None:
    logs = (await client.get("/api/v1/audit-logs", headers=auth(owner_context["token"]))).json()[
        "data"
    ]

    created = next(row for row in logs if row["action"] == "organization.created")
    assert created["actor_type"] == "USER"
    assert created["user_id"] is not None
    assert created["request_id"], "an audit row without a request id cannot be traced"


async def test_audit_metadata_never_contains_an_invitation_token(
    client: Any, owner_context: dict[str, Any]
) -> None:
    from tests.conftest import plaintext_for

    created = await invite(client, owner_context["token"], email="audited@example.com")
    plaintext = plaintext_for(created["id"])

    response = await client.get("/api/v1/audit-logs", headers=auth(owner_context["token"]))

    # Assert against the raw response body, not a parsed dict: `str(dict)` would
    # miss a token hidden in a nested structure that reprs differently.
    assert plaintext not in response.text
    assert plaintext[:12] not in response.text

    invitation_row = next(
        row for row in response.json()["data"] if row["action"] == "invitation.created"
    )
    assert invitation_row["metadata"] == {"email": "audited@example.com", "role": "MEMBER"}


# ---------------------------------------------------------------------------
# Append-only, enforced by the database
# ---------------------------------------------------------------------------


@pytest.fixture
def app_role_connection() -> Any:
    engine = create_engine(APP_DSN, isolation_level="AUTOCOMMIT")
    connection = engine.connect()
    yield connection
    connection.close()
    engine.dispose()


async def test_audit_logs_cannot_be_updated_by_the_application_role(
    client: Any, owner_context: dict[str, Any], app_role_connection: Any
) -> None:
    """``UPDATE`` raises ``InsufficientPrivilege`` -- the grant, not the code."""
    with pytest.raises(ProgrammingError) as caught:
        app_role_connection.execute(text("UPDATE audit_logs SET action = 'tampered'"))

    assert isinstance(caught.value.orig, psycopg.errors.InsufficientPrivilege)


async def test_audit_logs_cannot_be_deleted_by_the_application_role(
    client: Any, owner_context: dict[str, Any], app_role_connection: Any
) -> None:
    with pytest.raises(ProgrammingError) as caught:
        app_role_connection.execute(text("DELETE FROM audit_logs"))

    assert isinstance(caught.value.orig, psycopg.errors.InsufficientPrivilege)


def test_the_application_role_cannot_bypass_rls(app_role_connection: Any) -> None:
    """A misconfiguration that granted BYPASSRLS would make every policy inert."""
    row = app_role_connection.execute(
        text("SELECT rolbypassrls, rolsuper FROM pg_roles WHERE rolname = current_user")
    ).one()
    assert row.rolbypassrls is False
    assert row.rolsuper is False


# ---------------------------------------------------------------------------
# Row-level security, proven live
# ---------------------------------------------------------------------------


async def test_unset_guc_returns_zero_rows_not_all_rows(
    client: Any, owner_context: dict[str, Any], app_role_connection: Any
) -> None:
    """**The Phase 1 exit criterion.**

    With ``chase.organization_id`` unset, an org-owned table must return zero
    rows -- not every row. That is what turns a forgotten ``WHERE`` clause from a
    data breach into an empty result set (DATA_MODEL 2).
    """
    await invite(client, owner_context["token"], email="rls@example.com")

    owner = owner_engine()
    with owner.connect() as connection:
        totals = {
            table: connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
            for table in ("memberships", "invitations", "audit_logs")
        }
    owner.dispose()

    assert all(count > 0 for count in totals.values()), (
        f"fixtures must populate every RLS table for this test to mean anything: {totals}"
    )

    for table in ("memberships", "invitations", "audit_logs"):
        visible = app_role_connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
        assert visible == 0, (
            f"{table}: RLS leaked {visible} of {totals[table]} rows with the GUC unset"
        )


async def test_setting_the_guc_reveals_exactly_one_organization(
    client: Any, make_token: Any, planted_jwks: None, app_role_connection: Any
) -> None:
    organizations = []
    for subject, email, name in (
        ("user_rls_a", "rls.a@example.com", "RLS A"),
        ("user_rls_b", "rls.b@example.com", "RLS B"),
    ):
        token = make_token(subject=subject, email=email)
        created = await client.post(
            "/api/v1/organizations", json={"name": name}, headers=auth(token)
        )
        assert created.status_code == 201
        organizations.append(created.json()["id"])

    for organization_id in organizations:
        app_role_connection.execute(
            text("SELECT set_config('chase.organization_id', :oid, false)"),
            {"oid": organization_id},
        )
        rows = (
            app_role_connection.execute(text("SELECT organization_id FROM memberships"))
            .scalars()
            .all()
        )

        assert len(rows) == 1
        assert str(rows[0]) == organization_id


def test_an_invalid_guc_value_reveals_nothing(app_role_connection: Any) -> None:
    """A non-UUID GUC must error or return nothing -- never fall open."""
    app_role_connection.execute(
        text("SELECT set_config('chase.organization_id', 'not-a-uuid', false)")
    )
    # The cast inside chase_current_organization_id() fails, so the query errors
    # out. That is the correct outcome: the alternative to erroring would be
    # treating an unparseable scope as "no scope", and "no scope" must never be
    # the thing that decides which rows someone sees.
    with pytest.raises(DataError):
        app_role_connection.execute(text("SELECT count(*) FROM memberships")).scalar_one()


def test_rls_is_enabled_on_exactly_the_org_owned_tables(app_role_connection: Any) -> None:
    from chase.models import RLS_TABLES

    rows = app_role_connection.execute(
        text(
            "SELECT relname, relrowsecurity FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind = 'r'"
        )
    ).all()

    enabled = {name for name, secured in rows if secured}
    assert enabled == set(RLS_TABLES), (
        "RLS must be on exactly the org-owned tables; `users` is not org-owned and "
        "`organizations` is protected by membership resolution"
    )
