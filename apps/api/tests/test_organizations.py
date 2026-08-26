"""Organization lifecycle, onboarding gating, and the role matrix."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import auth, join_as


async def test_create_organization_makes_the_caller_owner(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    token = make_token(subject="user_a", email="a@example.com")
    response = await client.post(
        "/api/v1/organizations",
        json={"name": "Acme Supplies", "timezone": "Europe/London", "currency": "gbp"},
        headers=auth(token),
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["name"] == "Acme Supplies"
    assert body["currency"] == "GBP", "currency must be normalised at the boundary"
    assert body["approval_mode"] == "MANUAL"

    me = (await client.get("/api/v1/me", headers=auth(token))).json()
    assert me["role"] == "OWNER"
    assert me["organization"]["id"] == body["id"]
    assert me["onboarding"]["organization_created"] is True


async def test_second_organization_is_409_not_a_second_org(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    """One organization per user in V1 (API 3)."""
    token = make_token(subject="user_b", email="b@example.com")

    first = await client.post("/api/v1/organizations", json={"name": "First"}, headers=auth(token))
    assert first.status_code == 201

    second = await client.post(
        "/api/v1/organizations", json={"name": "Second"}, headers=auth(token)
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "ALREADY_A_MEMBER"

    me = (await client.get("/api/v1/me", headers=auth(token))).json()
    assert me["organization"]["name"] == "First"


async def test_user_without_membership_gets_onboarding_required(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    """409 ONBOARDING_REQUIRED, which the client routes to /onboarding."""
    token = make_token(subject="user_no_org", email="noorg@example.com")

    response = await client.get("/api/v1/organizations/current", headers=auth(token))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ONBOARDING_REQUIRED"


async def test_me_works_without_a_membership(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    """/me must answer normally -- it is how the client learns to onboard."""
    token = make_token(subject="user_no_org_2", email="noorg2@example.com")
    response = await client.get("/api/v1/me", headers=auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["organization"] is None
    assert body["role"] is None
    assert body["onboarding"]["organization_created"] is False


async def test_unknown_timezone_is_rejected(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    token = make_token(subject="user_tz", email="tz@example.com")
    response = await client.post(
        "/api/v1/organizations",
        json={"name": "Bad TZ", "timezone": "Mars/Olympus_Mons"},
        headers=auth(token),
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_unknown_body_field_is_rejected(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    """``extra="forbid"`` -- a typo'd field is a 422, never a silent no-op."""
    token = make_token(subject="user_extra", email="extra@example.com")
    response = await client.post(
        "/api/v1/organizations",
        json={"name": "Acme", "approval_mode": "AUTO"},
        headers=auth(token),
    )
    assert response.status_code == 422


async def test_update_settings_records_before_and_after(
    client: Any, owner_context: dict[str, Any]
) -> None:
    token = owner_context["token"]

    response = await client.patch(
        "/api/v1/organizations/current",
        json={"default_tone": "FIRM", "min_days_between_reminders": 9},
        headers=auth(token),
    )
    assert response.status_code == 200, response.text
    assert response.json()["default_tone"] == "FIRM"
    assert response.json()["min_days_between_reminders"] == 9

    logs = (await client.get("/api/v1/audit-logs", headers=auth(token))).json()["data"]
    update = next(row for row in logs if row["action"] == "organization.settings_updated")
    changes = update["metadata"]["changes"]
    assert changes["default_tone"] == {"from": "PROFESSIONAL", "to": "FIRM"}
    assert changes["min_days_between_reminders"] == {"from": 5, "to": 9}


async def test_organization_delete_is_soft(client: Any, owner_context: dict[str, Any]) -> None:
    token = owner_context["token"]
    response = await client.delete("/api/v1/organizations/current", headers=auth(token))
    assert response.status_code == 204

    # The row is retained; it is scheduled for deletion, not destroyed.
    from sqlalchemy import create_engine, text

    engine = create_engine("postgresql+psycopg://chase:chase@localhost:5432/chase_test")
    with engine.connect() as connection:
        deleted_at = connection.execute(
            text("SELECT deleted_at FROM organizations WHERE id = :oid"),
            {"oid": owner_context["organization"]["id"]},
        ).scalar_one()
    engine.dispose()
    assert deleted_at is not None


# --- Role matrix (API 1.4) ---------------------------------------------------


@pytest.mark.parametrize(
    ("role", "expected_status"),
    [("ADMIN", 200), ("MEMBER", 403)],
)
async def test_settings_edit_requires_admin(
    client: Any,
    owner_context: dict[str, Any],
    make_token: Any,
    role: str,
    expected_status: int,
) -> None:
    member_token = await join_as(
        client,
        owner_context["token"],
        make_token,
        email=f"{role.lower()}@example.com",
        subject=f"user_{role.lower()}",
        role=role,
    )

    response = await client.patch(
        "/api/v1/organizations/current",
        json={"default_tone": "FRIENDLY"},
        headers=auth(member_token),
    )
    assert response.status_code == expected_status


async def test_only_owner_may_delete_the_organization(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    admin_token = await join_as(
        client,
        owner_context["token"],
        make_token,
        email="deleteadmin@example.com",
        subject="user_delete_admin",
        role="ADMIN",
    )

    response = await client.delete("/api/v1/organizations/current", headers=auth(admin_token))
    assert response.status_code == 403


async def test_member_can_read_but_not_invite(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    member_token = await join_as(
        client,
        owner_context["token"],
        make_token,
        email="readonly@example.com",
        subject="user_readonly",
        role="MEMBER",
    )

    assert (await client.get("/api/v1/memberships", headers=auth(member_token))).status_code == 200

    response = await client.post(
        "/api/v1/memberships/invitations",
        json={"email": "someone@example.com", "role": "MEMBER"},
        headers=auth(member_token),
    )
    assert response.status_code == 403


async def test_owner_role_cannot_be_changed_or_removed(
    client: Any, owner_context: dict[str, Any]
) -> None:
    token = owner_context["token"]
    members = (await client.get("/api/v1/memberships", headers=auth(token))).json()["data"]
    owner_membership = next(m for m in members if m["role"] == "OWNER")

    demote = await client.patch(
        f"/api/v1/memberships/{owner_membership['id']}",
        json={"role": "ADMIN"},
        headers=auth(token),
    )
    assert demote.status_code == 409
    assert demote.json()["error"]["code"] == "LAST_OWNER"

    remove = await client.delete(
        f"/api/v1/memberships/{owner_membership['id']}", headers=auth(token)
    )
    assert remove.status_code == 409


async def test_promoting_to_owner_is_refused(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    """Rejected at the schema boundary: OWNER is not in the accepted literal set."""
    member_token = await join_as(
        client,
        owner_context["token"],
        make_token,
        email="wannabe@example.com",
        subject="user_wannabe",
        role="MEMBER",
    )
    assert member_token

    members = (
        await client.get("/api/v1/memberships", headers=auth(owner_context["token"]))
    ).json()["data"]
    target = next(m for m in members if m["user"]["email"] == "wannabe@example.com")

    response = await client.patch(
        f"/api/v1/memberships/{target['id']}",
        json={"role": "OWNER"},
        headers=auth(owner_context["token"]),
    )
    assert response.status_code == 422


async def test_organization_creation_rate_limit_returns_429_with_retry_after(
    client: Any, make_token: Any, planted_jwks: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3/hour per user by default (API 4).

    Keyed by user rather than by IP: an IP key would punish everyone behind one
    NAT and would be trivially evaded by anyone who cared.
    """
    from chase.config import get_settings

    monkeypatch.setattr(get_settings(), "rate_limit_org_create_per_hour", 2)

    token = make_token(subject="user_ratelimited", email="ratelimited@example.com")

    first = await client.post("/api/v1/organizations", json={"name": "First"}, headers=auth(token))
    assert first.status_code == 201

    # The second is refused by the one-org-per-user rule, but it still spends a
    # token -- which is the point: a limit that only counted successes would let
    # someone hammer the endpoint for free.
    second = await client.post(
        "/api/v1/organizations", json={"name": "Second"}, headers=auth(token)
    )
    assert second.status_code == 409

    third = await client.post("/api/v1/organizations", json={"name": "Third"}, headers=auth(token))
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "RATE_LIMITED"
    assert int(third.headers["Retry-After"]) >= 1


async def test_the_rate_limit_is_per_user_not_global(
    client: Any, make_token: Any, planted_jwks: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chase.config import get_settings

    monkeypatch.setattr(get_settings(), "rate_limit_org_create_per_hour", 1)

    exhausted = make_token(subject="user_exhausted", email="exhausted@example.com")
    assert (
        await client.post("/api/v1/organizations", json={"name": "A"}, headers=auth(exhausted))
    ).status_code == 201
    assert (
        await client.post("/api/v1/organizations", json={"name": "B"}, headers=auth(exhausted))
    ).status_code == 429

    # A different user is unaffected.
    other = make_token(subject="user_unaffected", email="unaffected@example.com")
    assert (
        await client.post("/api/v1/organizations", json={"name": "C"}, headers=auth(other))
    ).status_code == 201
