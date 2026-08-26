"""Invitations: hashed at rest, single-use, expiring, and email-bound.

An invite link grants entry to an organization holding another company's
receivables. These tests exist because every one of the properties below is
load-bearing, and each fails silently if it regresses.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text

from tests.conftest import auth, invite, owner_engine, plaintext_for, token_hash_of


async def test_invitation_appears_in_the_pending_list(
    client: Any, owner_context: dict[str, Any]
) -> None:
    token = owner_context["token"]
    created = await invite(client, token, email="colleague@example.com", role="ADMIN")

    listing = (await client.get("/api/v1/memberships/invitations", headers=auth(token))).json()

    assert [row["id"] for row in listing["data"]] == [created["id"]]
    assert listing["data"][0]["role"] == "ADMIN"


async def test_the_token_is_never_returned_by_the_api(
    client: Any, owner_context: dict[str, Any]
) -> None:
    """No response body carries the token, or any prefix of it."""
    token = owner_context["token"]
    created = await invite(client, token, email="secret@example.com")
    plaintext = plaintext_for(created["id"])

    listing = await client.get("/api/v1/memberships/invitations", headers=auth(token))

    for body in (str(created), listing.text):
        assert plaintext not in body
        assert plaintext[:12] not in body
    assert "token" not in created


async def test_the_token_is_stored_hashed_not_in_plaintext(
    client: Any, owner_context: dict[str, Any]
) -> None:
    """A database dump must contain no usable invitation link."""
    created = await invite(client, owner_context["token"], email="hashed@example.com")
    plaintext = plaintext_for(created["id"])

    engine = owner_engine()
    with engine.connect() as connection:
        row = (
            connection.execute(
                text("SELECT * FROM invitations WHERE id = :iid"), {"iid": created["id"]}
            )
            .mappings()
            .one()
        )
    engine.dispose()

    assert plaintext not in str(dict(row))
    assert row["token_hash"] == token_hash_of(created["id"])
    assert len(row["token_hash"]) == 64, "SHA-256 hex"


async def test_the_plaintext_token_appears_in_no_log_line(
    client: Any, owner_context: dict[str, Any], caplog: Any
) -> None:
    """Log-capture assertion -- a Phase 1 exit criterion."""
    with caplog.at_level(logging.DEBUG):
        created = await invite(client, owner_context["token"], email="quiet@example.com")

    plaintext = plaintext_for(created["id"])
    captured = "\n".join(record.getMessage() for record in caplog.records)

    assert plaintext not in captured
    assert plaintext[:12] not in captured


async def test_accepting_joins_the_organization(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    created = await invite(client, owner_context["token"], email="joiner@example.com")

    joiner = make_token(subject="user_joiner", email="joiner@example.com")
    response = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": plaintext_for(created["id"])},
        headers=auth(joiner),
    )

    assert response.status_code == 201, response.text
    assert response.json()["role"] == "MEMBER"

    me = (await client.get("/api/v1/me", headers=auth(joiner))).json()
    assert me["organization"]["id"] == owner_context["organization"]["id"]


async def test_a_verified_email_mismatch_is_refused(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    """**The load-bearing check.**

    A forwarded link is inert in a stranger's hands: acceptance compares against
    Clerk's verified address, not against anything the client sends.
    """
    created = await invite(client, owner_context["token"], email="intended@example.com")

    interloper = make_token(subject="user_interloper", email="someone.else@example.com")
    response = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": plaintext_for(created["id"])},
        headers=auth(interloper),
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "INVITATION_EMAIL_MISMATCH"

    me = (await client.get("/api/v1/me", headers=auth(interloper))).json()
    assert me["organization"] is None


async def test_an_unverified_email_cannot_accept(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    """An unverified address is an unproven claim.

    Otherwise anyone who can type a colleague's address into a signup form walks
    into that colleague's organization.
    """
    created = await invite(client, owner_context["token"], email="unverified@example.com")

    claimant = make_token(
        subject="user_unverified", email="unverified@example.com", email_verified=False
    )
    response = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": plaintext_for(created["id"])},
        headers=auth(claimant),
    )
    assert response.status_code == 403


async def test_email_matching_is_case_insensitive(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    """CITEXT: capitalising your own address must not lock you out."""
    created = await invite(client, owner_context["token"], email="MixedCase@Example.com")

    joiner = make_token(subject="user_mixed", email="mixedcase@example.com")
    response = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": plaintext_for(created["id"])},
        headers=auth(joiner),
    )
    assert response.status_code == 201, response.text


async def test_a_token_can_only_be_used_once(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    created = await invite(client, owner_context["token"], email="once@example.com")
    plaintext = plaintext_for(created["id"])

    first = make_token(subject="user_first", email="once@example.com")
    assert (
        await client.post(
            "/api/v1/memberships/invitations/accept",
            json={"token": plaintext},
            headers=auth(first),
        )
    ).status_code == 201

    second = make_token(subject="user_second", email="once@example.com")
    replay = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": plaintext},
        headers=auth(second),
    )
    assert replay.status_code == 404
    assert replay.json()["error"]["code"] == "INVITATION_NOT_FOUND"


async def test_an_expired_invitation_is_refused(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    created = await invite(client, owner_context["token"], email="late@example.com")

    engine = owner_engine()
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE invitations SET expires_at = now() - interval '1 hour' WHERE id = :iid"),
            {"iid": created["id"]},
        )
    engine.dispose()

    joiner = make_token(subject="user_late", email="late@example.com")
    response = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": plaintext_for(created["id"])},
        headers=auth(joiner),
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVITATION_EXPIRED"


async def test_an_unknown_token_is_404(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    """Indistinguishable from an expired or already-used one, by design."""
    stranger = make_token(subject="user_stranger", email="stranger@example.com")
    response = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": "a" * 64},
        headers=auth(stranger),
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "INVITATION_NOT_FOUND"


async def test_inviting_a_pending_address_twice_is_409(
    client: Any, owner_context: dict[str, Any]
) -> None:
    token = owner_context["token"]
    await invite(client, token, email="dupe@example.com")

    response = await client.post(
        "/api/v1/memberships/invitations",
        json={"email": "dupe@example.com", "role": "MEMBER"},
        headers=auth(token),
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVITATION_ALREADY_EXISTS"


async def test_inviting_an_existing_member_is_409(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    from tests.conftest import join_as

    await join_as(
        client,
        owner_context["token"],
        make_token,
        email="already@example.com",
        subject="user_already",
        role="MEMBER",
    )

    response = await client.post(
        "/api/v1/memberships/invitations",
        json={"email": "already@example.com", "role": "MEMBER"},
        headers=auth(owner_context["token"]),
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ALREADY_A_MEMBER"


async def test_a_user_who_already_has_an_org_cannot_accept(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    """One organization per user (V1)."""
    created = await invite(client, owner_context["token"], email="hasorg@example.com")

    other = make_token(subject="user_hasorg", email="hasorg@example.com")
    assert (
        await client.post(
            "/api/v1/organizations", json={"name": "Their Own Co"}, headers=auth(other)
        )
    ).status_code == 201

    response = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": plaintext_for(created["id"])},
        headers=auth(other),
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ALREADY_A_MEMBER"


async def test_revoking_an_invitation_makes_the_token_dead(
    client: Any, owner_context: dict[str, Any], make_token: Any
) -> None:
    token = owner_context["token"]
    created = await invite(client, token, email="revoked@example.com")
    plaintext = plaintext_for(created["id"])

    assert (
        await client.delete(f"/api/v1/memberships/invitations/{created['id']}", headers=auth(token))
    ).status_code == 204

    joiner = make_token(subject="user_revoked", email="revoked@example.com")
    response = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": plaintext},
        headers=auth(joiner),
    )
    assert response.status_code == 404


async def test_sending_an_invitation_enqueues_exactly_one_email(
    client: Any, owner_context: dict[str, Any], enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    """Enqueued after the commit, with the plaintext passed as an argument."""
    created = await invite(client, owner_context["token"], email="mailed@example.com")

    jobs = [job for job in enqueued if job[0] == "send_invitation_email"]
    assert len(jobs) == 1
    assert jobs[0][1]["invitation_id"] == created["id"]
    assert jobs[0][1]["token"] == plaintext_for(created["id"])


async def test_invitation_rate_limit_returns_429_with_retry_after(
    client: Any, owner_context: dict[str, Any], monkeypatch: Any
) -> None:
    from chase.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_invite_per_hour", 2)

    token = owner_context["token"]
    for index in range(2):
        await invite(client, token, email=f"burst{index}@example.com")

    response = await client.post(
        "/api/v1/memberships/invitations",
        json={"email": "burst-over@example.com", "role": "MEMBER"},
        headers=auth(token),
    )
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "RATE_LIMITED"
    assert int(response.headers["Retry-After"]) >= 1
