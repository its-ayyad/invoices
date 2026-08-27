"""The QuickBooks webhook: signature, CloudEvents, idempotency, multi-company.

Three Phase 2 exit criteria live here. Each corresponds to a way the handler
fails *dangerously* rather than loudly.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import text

from tests.conftest import owner_engine

VERIFIER = "qbo-verifier-token-for-tests"


def signed(payload: Any) -> tuple[bytes, dict[str, str]]:
    """Sign exactly as Intuit does: HMAC-SHA256 over the raw body, base64."""
    body = json.dumps(payload).encode()
    digest = hmac.new(VERIFIER.encode(), body, hashlib.sha256).digest()
    return body, {
        "intuit-signature": base64.b64encode(digest).decode(),
        "content-type": "application/json",
    }


def event(
    event_id: str,
    *,
    realm: str = "9130347",
    entity: str = "invoice",
    operation: str = "updated",
    entity_id: str = "148",
) -> dict[str, Any]:
    """Intuit's CloudEvents sample-app shape."""
    return {
        "specversion": "1.0",
        "id": event_id,
        "source": "https://quickbooks.intuit.com/",
        "type": f"qbo.{entity}.{operation}.v1",
        "intuitaccountid": realm,
        "intuitentityid": entity_id,
        "datacontenttype": "application/json",
        "time": "2026-08-27T10:00:00Z",
    }


async def post_webhook(client: Any, payload: Any, headers: dict[str, str] | None = None) -> Any:
    body, signed_headers = signed(payload)
    return await client.post(
        "/api/v1/webhooks/quickbooks", content=body, headers=headers or signed_headers
    )


def webhook_rows() -> list[dict[str, Any]]:
    engine = owner_engine()
    with engine.connect() as connection:
        rows = [
            dict(row)
            for row in connection.execute(
                text("SELECT * FROM webhook_events WHERE provider = 'QUICKBOOKS'")
            ).mappings()
        ]
    engine.dispose()
    return rows


@pytest.fixture(autouse=True)
def verifier_token(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Configure the verifier via the ENVIRONMENT, not the Settings instance.

    The `app` fixture calls `get_settings.cache_clear()` and rebuilds Settings,
    so an instance patched here would be discarded before the handler ever saw
    it -- the request would 401 for a reason that has nothing to do with the
    behaviour under test.
    """
    import os

    from chase.config import get_settings

    monkeypatch.setitem(os.environ, "QUICKBOOKS_WEBHOOK_VERIFIER_TOKEN", VERIFIER)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Signature verification
# ---------------------------------------------------------------------------


async def test_a_forged_webhook_is_rejected_and_records_nothing(client: Any) -> None:
    """**Exit criterion.** A bad signature cannot create or alter anything."""
    body = json.dumps([event("evt-forged")]).encode()
    response = await client.post(
        "/api/v1/webhooks/quickbooks",
        content=body,
        headers={"intuit-signature": base64.b64encode(b"wrong").decode()},
    )

    assert response.status_code == 401
    assert webhook_rows() == []


async def test_a_webhook_with_no_signature_is_rejected(client: Any) -> None:
    response = await client.post(
        "/api/v1/webhooks/quickbooks",
        content=json.dumps([event("evt-x")]).encode(),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 401


async def test_a_tampered_body_fails_verification(client: Any) -> None:
    """Signed over the raw bytes: one changed byte must fail."""
    body, headers = signed([event("evt-1", entity_id="148")])
    tampered = body.replace(b'"148"', b'"999"')
    assert tampered != body

    response = await client.post("/api/v1/webhooks/quickbooks", content=tampered, headers=headers)
    assert response.status_code == 401


async def test_verification_fails_closed_when_no_verifier_is_configured(
    client: Any, monkeypatch: Any
) -> None:
    """An unconfigured secret must never mean "accept anything"."""
    import os

    from chase.config import get_settings

    monkeypatch.setitem(os.environ, "QUICKBOOKS_WEBHOOK_VERIFIER_TOKEN", "")
    get_settings.cache_clear()

    response = await post_webhook(client, [event("evt-noverifier")])
    assert response.status_code == 401


async def test_the_signature_header_is_matched_case_insensitively(client: Any) -> None:
    """HTTP header casing is not guaranteed, and ASGI normalises differently."""
    body, headers = signed([event("evt-case")])
    upper = {"Intuit-Signature": headers["intuit-signature"], "content-type": "application/json"}

    response = await client.post("/api/v1/webhooks/quickbooks", content=body, headers=upper)
    assert response.status_code == 202


# ---------------------------------------------------------------------------
# CloudEvents + idempotency (QB2a, QB3a)
# ---------------------------------------------------------------------------


async def test_a_valid_webhook_is_recorded_under_its_event_id(
    client: Any, enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    """**QB3a.** `event.id` goes straight into `external_event_id`."""
    response = await post_webhook(client, [event("evt-abc-123")])
    assert response.status_code == 202

    rows = webhook_rows()
    assert len(rows) == 1
    assert rows[0]["external_event_id"] == "evt-abc-123"
    assert rows[0]["signature_valid"] is True
    assert rows[0]["status"] == "RECEIVED"


async def test_no_raw_provider_json_is_persisted(client: Any) -> None:
    """**QB7.** Only routing facts, never the provider's own payload.

    It is another company's financial data, with no Phase 2 consumer and a real
    retention liability.
    """
    await post_webhook(client, [event("evt-payload")])

    stored = webhook_rows()[0]["payload"]
    assert set(stored) == {"entity", "operation", "external_id", "realm_id"}
    assert "specversion" not in stored
    assert "source" not in stored


async def test_a_replayed_delivery_produces_exactly_one_event(
    client: Any, enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    """**Exit criterion.** Same `event.id`, delivered three times.

    `U (provider, external_event_id)` collapses duplicates -- the constraint
    Phase 1 built for exactly this, now fed a provider-supplied id instead of a
    derived tuple.
    """
    payload = [event("evt-replay")]
    for _ in range(3):
        assert (await post_webhook(client, payload)).status_code == 202

    rows = webhook_rows()
    assert len(rows) == 1

    jobs = [job for job in enqueued if job[0] == "process_quickbooks_event"]
    assert len(jobs) == 1, "a duplicate delivery must not re-enqueue work"


async def test_one_delivery_carrying_two_companies_routes_each_separately(
    client: Any, enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    """**QB10.** Assuming one realm per request would misroute a tenant's data."""
    await post_webhook(
        client,
        [
            event("evt-a1", realm="AAA", entity_id="1"),
            event("evt-b1", realm="BBB", entity_id="2"),
        ],
    )

    rows = webhook_rows()
    assert {r["external_event_id"] for r in rows} == {"evt-a1", "evt-b1"}
    assert {r["payload"]["realm_id"] for r in rows} == {"AAA", "BBB"}

    jobs = [job for job in enqueued if job[0] == "process_quickbooks_event"]
    assert len(jobs) == 2, "one enqueued sync per company"
    assert {job[1]["realm_id"] for job in jobs} == {"AAA", "BBB"}


async def test_several_events_for_one_company_enqueue_a_single_sync(
    client: Any, enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    """Five changed invoices in one company is one re-fetch, not five."""
    await post_webhook(
        client, [event(f"evt-{i}", realm="SAME", entity_id=str(i)) for i in range(5)]
    )

    assert len(webhook_rows()) == 5
    jobs = [job for job in enqueued if job[0] == "process_quickbooks_event"]
    assert len(jobs) == 1
    assert len(jobs[0][1]["webhook_event_ids"]) == 5


async def test_an_unhandled_entity_is_not_recorded_or_enqueued(
    client: Any, enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    """Phase 2 syncs three entities. A Vendor change is logged and dropped."""
    response = await post_webhook(client, [event("evt-vendor", entity="vendor")])

    assert response.status_code == 202
    assert webhook_rows() == []
    assert not [job for job in enqueued if job[0] == "process_quickbooks_event"]


async def test_the_secondary_field_shape_is_also_accepted(client: Any) -> None:
    """[C] Sources disagree on field names; both must work.

    A parser that only knew one spelling would silently drop every event.
    """
    response = await post_webhook(
        client,
        [
            {
                "specversion": "1.0",
                "id": "evt-alt-shape",
                "type": "com.intuit.quickbooks.accounting.customer.created",
                "subject": "9130347",
                "data": {"id": "58"},
                "time": "2026-08-27T10:00:00Z",
            }
        ],
    )
    assert response.status_code == 202

    rows = webhook_rows()
    assert len(rows) == 1
    assert rows[0]["payload"]["entity"] == "Customer"
    assert rows[0]["payload"]["realm_id"] == "9130347"


async def test_an_uninterpretable_but_signed_payload_answers_202(client: Any) -> None:
    """Retrying will not make it parseable, and an error makes Intuit redeliver."""
    response = await post_webhook(client, {"unexpected": "shape"})
    assert response.status_code == 202
    assert webhook_rows() == []


async def test_malformed_json_with_a_valid_signature_is_a_400(client: Any) -> None:
    body = b"{not json"
    digest = hmac.new(VERIFIER.encode(), body, hashlib.sha256).digest()
    response = await client.post(
        "/api/v1/webhooks/quickbooks",
        content=body,
        headers={"intuit-signature": base64.b64encode(digest).decode()},
    )
    assert response.status_code == 400
