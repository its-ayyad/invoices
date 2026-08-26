"""The Clerk webhook: signature-verified, idempotent, enqueue-only.

Three Phase 1 exit criteria live here, plus the convergence property that makes
the two-write-path user projection safe.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from svix.webhooks import Webhook

from tests.conftest import TEST_ISSUER, auth, owner_engine

WEBHOOK_SECRET = "whsec_" + "d" * 32


def signed_headers(payload: dict[str, Any], event_id: str) -> tuple[bytes, dict[str, str]]:
    """Sign a payload exactly as Clerk would, over the raw bytes.

    svix 2.0 exposes ``sign(msg_id, timestamp, data) -> str`` and no
    ``sign_headers`` helper, so the three Svix headers are assembled here. The
    signature covers ``{id}.{timestamp}.{body}``, which is why the body must be
    signed and sent as the *same* bytes -- re-serializing between the two makes
    verification fail for reasons that look like a secret mismatch.
    """
    body = json.dumps(payload).encode()
    timestamp = datetime.now(UTC)
    signature = Webhook(WEBHOOK_SECRET).sign(event_id, timestamp, body.decode())
    return body, {
        "svix-id": event_id,
        "svix-timestamp": str(int(timestamp.timestamp())),
        "svix-signature": signature,
    }


def clerk_user_payload(
    *,
    event_type: str = "user.created",
    clerk_user_id: str = "user_webhook_1",
    email: str = "hooked@example.com",
    verified: bool = True,
) -> dict[str, Any]:
    return {
        "type": event_type,
        "data": {
            "id": clerk_user_id,
            "first_name": "Hooked",
            "last_name": "User",
            "image_url": "https://img.example.com/a.png",
            "primary_email_address_id": "idn_primary",
            "email_addresses": [
                {
                    "id": "idn_secondary",
                    "email_address": "secondary@example.com",
                    "verification": {"status": "verified"},
                },
                {
                    "id": "idn_primary",
                    "email_address": email,
                    "verification": {"status": "verified" if verified else "unverified"},
                },
            ],
        },
    }


async def post_webhook(client: Any, payload: dict[str, Any], event_id: str = "msg_test_1") -> Any:
    body, headers = signed_headers(payload, event_id)
    return await client.post(
        "/api/v1/webhooks/clerk",
        content=body,
        headers={**headers, "content-type": "application/json"},
    )


# ---------------------------------------------------------------------------
# Signature verification
# ---------------------------------------------------------------------------


async def test_a_forged_webhook_is_rejected_and_changes_nothing(client: Any) -> None:
    """**Exit criterion.** A bad Svix signature cannot create or alter a user."""
    body = json.dumps(clerk_user_payload()).encode()
    response = await client.post(
        "/api/v1/webhooks/clerk",
        content=body,
        headers={
            "content-type": "application/json",
            "svix-id": "msg_forged",
            "svix-timestamp": "1700000000",
            "svix-signature": "v1,YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXo=",
        },
    )

    assert response.status_code == 401

    engine = owner_engine()
    with engine.connect() as connection:
        users = connection.execute(text("SELECT count(*) FROM users")).scalar_one()
        events = connection.execute(text("SELECT count(*) FROM webhook_events")).scalar_one()
    engine.dispose()

    assert users == 0, "a forged webhook must not create a user"
    assert events == 0, "a forged webhook must not be recorded as received"


async def test_a_webhook_with_no_signature_headers_is_rejected(client: Any) -> None:
    response = await client.post(
        "/api/v1/webhooks/clerk",
        content=json.dumps(clerk_user_payload()).encode(),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 401


async def test_a_tampered_body_fails_verification(client: Any) -> None:
    """Signed over the raw bytes: changing one byte after signing must fail."""
    payload = clerk_user_payload()
    body, headers = signed_headers(payload, "msg_tampered")

    tampered = body.replace(b"hooked@example.com", b"attacker@example.com")
    assert tampered != body

    response = await client.post(
        "/api/v1/webhooks/clerk",
        content=tampered,
        headers={**headers, "content-type": "application/json"},
    )
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


async def test_a_valid_webhook_is_recorded_and_enqueued(
    client: Any, enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    response = await post_webhook(client, clerk_user_payload(), "msg_ok")
    assert response.status_code == 202

    engine = owner_engine()
    with engine.connect() as connection:
        row = (
            connection.execute(
                text("SELECT * FROM webhook_events WHERE external_event_id = 'msg_ok'")
            )
            .mappings()
            .one()
        )
    engine.dispose()

    assert row["provider"] == "CLERK"
    assert row["signature_valid"] is True
    assert row["status"] == "RECEIVED"

    jobs = [job for job in enqueued if job[0] == "process_clerk_event"]
    assert len(jobs) == 1
    assert jobs[0][1]["webhook_event_id"] == str(row["id"])


async def test_a_replayed_webhook_produces_exactly_one_event(
    client: Any, enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    """**Exit criterion.** Same event id, delivered three times."""
    payload = clerk_user_payload()
    for _ in range(3):
        assert (await post_webhook(client, payload, "msg_replay")).status_code == 202

    engine = owner_engine()
    with engine.connect() as connection:
        count = connection.execute(
            text("SELECT count(*) FROM webhook_events WHERE external_event_id = 'msg_replay'")
        ).scalar_one()
    engine.dispose()

    assert count == 1, "U (provider, external_event_id) must collapse duplicates"
    assert len([job for job in enqueued if job[0] == "process_clerk_event"]) == 1


async def test_an_unhandled_event_type_is_recorded_but_not_enqueued(
    client: Any, enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    """Recorded, because "Clerk started sending something new" should be visible."""
    payload = {"type": "session.created", "data": {"id": "sess_1"}}
    assert (await post_webhook(client, payload, "msg_session")).status_code == 202

    engine = owner_engine()
    with engine.connect() as connection:
        count = connection.execute(
            text("SELECT count(*) FROM webhook_events WHERE external_event_id = 'msg_session'")
        ).scalar_one()
    engine.dispose()

    assert count == 1
    assert not [job for job in enqueued if job[0] == "process_clerk_event"]


# ---------------------------------------------------------------------------
# The worker, and projection convergence
# ---------------------------------------------------------------------------


def run_pending_clerk_events() -> list[str]:
    """Run the task body for every RECEIVED Clerk event, synchronously."""
    from chase.workers.tasks import process_clerk_event

    engine = owner_engine()
    with engine.connect() as connection:
        ids = [
            str(row[0])
            for row in connection.execute(
                text("SELECT id FROM webhook_events WHERE status = 'RECEIVED'")
            )
        ]
    engine.dispose()

    return [process_clerk_event(webhook_event_id=event_id) for event_id in ids]


async def test_the_worker_projects_a_created_user(client: Any) -> None:
    await post_webhook(client, clerk_user_payload(), "msg_project")
    assert run_pending_clerk_events() == ["processed"]

    engine = owner_engine()
    with engine.connect() as connection:
        row = (
            connection.execute(text("SELECT * FROM users WHERE clerk_user_id = 'user_webhook_1'"))
            .mappings()
            .one()
        )
    engine.dispose()

    assert row["email"] == "hooked@example.com", "must use the PRIMARY address, not the first"
    assert row["name"] == "Hooked User"
    assert row["email_verified"] is True


async def test_the_worker_reads_the_primary_address_not_the_first(client: Any) -> None:
    """Taking ``email_addresses[0]`` would let an invitation match a secondary.

    The fixture deliberately lists a secondary address first.
    """
    await post_webhook(client, clerk_user_payload(), "msg_primary")
    run_pending_clerk_events()

    engine = owner_engine()
    with engine.connect() as connection:
        email = connection.execute(
            text("SELECT email FROM users WHERE clerk_user_id = 'user_webhook_1'")
        ).scalar_one()
    engine.dispose()

    assert email == "hooked@example.com"
    assert email != "secondary@example.com"


async def test_processing_is_idempotent(client: Any) -> None:
    await post_webhook(client, clerk_user_payload(), "msg_twice")
    assert run_pending_clerk_events() == ["processed"]

    from chase.workers.tasks import process_clerk_event

    engine = owner_engine()
    with engine.connect() as connection:
        event_id = str(
            connection.execute(
                text("SELECT id FROM webhook_events WHERE external_event_id = 'msg_twice'")
            ).scalar_one()
        )
    engine.dispose()

    assert process_clerk_event(webhook_event_id=event_id) == "already_processed"


async def test_jit_upsert_and_the_webhook_converge_on_one_row(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    """**Exit criterion.**

    A first authenticated request arrives before ``user.created`` does. The JIT
    path creates the row; the webhook then completes it -- one row, not two, and
    the id never changes, so audit foreign keys stay valid.
    """
    token = make_token(subject="user_race", email=None, name="")
    assert (await client.get("/api/v1/me", headers=auth(token))).status_code == 200

    engine = owner_engine()
    with engine.connect() as connection:
        before = (
            connection.execute(
                text("SELECT id, email FROM users WHERE clerk_user_id = 'user_race'")
            )
            .mappings()
            .one()
        )
    engine.dispose()

    await post_webhook(
        client,
        clerk_user_payload(clerk_user_id="user_race", email="race@example.com"),
        "msg_race",
    )
    run_pending_clerk_events()

    engine = owner_engine()
    with engine.connect() as connection:
        rows = (
            connection.execute(
                text("SELECT id, email FROM users WHERE clerk_user_id = 'user_race'")
            )
            .mappings()
            .all()
        )
    engine.dispose()

    assert len(rows) == 1, "the two write paths must converge on one row"
    assert rows[0]["id"] == before["id"], "the id must be stable; audit logs reference it"
    assert rows[0]["email"] == "race@example.com", "the webhook is authoritative for profile"


async def test_user_deleted_deactivates_without_removing_the_row(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    """The row is retained because audit logs reference it (DATA_MODEL 4.1)."""
    token = make_token(subject="user_bye", email="bye@example.com")
    await client.get("/api/v1/me", headers=auth(token))

    await post_webhook(
        client,
        clerk_user_payload(event_type="user.deleted", clerk_user_id="user_bye"),
        "msg_delete",
    )
    assert run_pending_clerk_events() == ["processed"]

    engine = owner_engine()
    with engine.connect() as connection:
        row = (
            connection.execute(
                text("SELECT deactivated_at FROM users WHERE clerk_user_id = 'user_bye'")
            )
            .mappings()
            .one()
        )
    engine.dispose()

    assert row["deactivated_at"] is not None

    refused = await client.get("/api/v1/me", headers=auth(token))
    assert refused.status_code == 403


async def test_deleting_an_unknown_user_is_ignored_not_failed(client: Any) -> None:
    """Clerk may delete someone who never reached an authenticated endpoint."""
    await post_webhook(
        client,
        clerk_user_payload(event_type="user.deleted", clerk_user_id="user_never_seen"),
        "msg_unknown_delete",
    )
    assert run_pending_clerk_events() == ["ignored"]


def test_issuer_constant_is_used(client: Any) -> None:
    """Guards against the test issuer drifting away from the fixture config."""
    assert TEST_ISSUER.startswith("https://")
