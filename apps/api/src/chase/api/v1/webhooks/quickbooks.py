"""``POST /api/v1/webhooks/quickbooks`` -- verify, record, enqueue, 200.

Structurally identical to the Clerk handler (Phase 1), for the same reasons, with
three QuickBooks-specific properties:

**CloudEvents v1.0 only** (QB2a). The legacy `eventNotifications` envelope is not
implemented: its migration deadline passed on 2026-07-31.

**One request may carry events for several companies** (QB10). Each event is
recorded and routed on its own realm. Treating the first realm as authoritative
for the batch would misroute another tenant's notification -- a cross-tenant bug
in the most security-sensitive handler in the system.

**`event.id` is the idempotency key** (QB3a), written straight into
`webhook_events.external_event_id` where Phase 1's `U (provider,
external_event_id)` collapses duplicate deliveries.

The endpoint must answer within **3 seconds** (V9), so it does no domain work at
all: realm resolution and the actual re-fetch happen in the worker.
"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from fastapi import APIRouter, Request, Response, status

from chase.api.v1.deps import SessionDep, SettingsDep
from chase.core.logging import get_logger
from chase.models.enums import AccountingProviderName, WebhookProvider
from chase.providers.accounting.registry import get_accounting_provider
from chase.repositories.webhook_events import WebhookEventRepository
from chase.workers.sync_tasks import process_quickbooks_event

log = get_logger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

#: The three entities Phase 2 syncs. Anything else is recorded and ignored --
#: recorded, because "Intuit started sending us Vendors" is worth being able to
#: see, and ignoring silently makes that invisible.
HANDLED_ENTITIES = frozenset({"Customer", "Invoice", "Payment"})

MAX_BODY_BYTES = 1_048_576  # 1 MiB; a batched CloudEvents delivery is far smaller.


@router.post(
    "/quickbooks",
    status_code=status.HTTP_202_ACCEPTED,
    include_in_schema=False,
    summary="QuickBooks webhook consumer (intuit-signature)",
)
async def quickbooks_webhook(
    request: Request, session: SessionDep, settings: SettingsDep
) -> Response:
    raw_body = await request.body()

    if len(raw_body) > MAX_BODY_BYTES:
        log.warning("webhook.quickbooks.body_too_large", size=len(raw_body))
        return Response(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

    provider = get_accounting_provider(AccountingProviderName.QUICKBOOKS, settings)

    # Verify against the RAW bytes, before anything parses them. Re-serialising
    # parsed JSON produces different bytes and the signature would never match.
    if not provider.verify_webhook(raw_body, dict(request.headers)):
        # Logged with the source IP, never with the body (API 3).
        log.warning(
            "webhook.quickbooks.invalid_signature",
            source_ip=request.client.host if request.client else None,
        )
        return Response(status_code=status.HTTP_401_UNAUTHORIZED)

    try:
        payload: Any = json.loads(raw_body)
    except ValueError:
        log.warning("webhook.quickbooks.malformed_json")
        return Response(status_code=status.HTTP_400_BAD_REQUEST)

    notifications = provider.parse_webhook(raw_body)
    if not notifications:
        # A verified delivery we could not interpret. 202 rather than an error:
        # retrying will not make it parseable, and an error status would make
        # Intuit redeliver something we will never understand.
        log.info("webhook.quickbooks.no_actionable_events", body_type=type(payload).__name__)
        return Response(status_code=status.HTTP_202_ACCEPTED)

    repository = WebhookEventRepository(session)

    # Group by realm so each company gets exactly one sync enqueued, however
    # many of its entities changed in this delivery (QB10).
    realms: dict[str, list[str]] = defaultdict(list)
    recorded = 0

    for notification in notifications:
        if notification.entity not in HANDLED_ENTITIES:
            log.info(
                "webhook.quickbooks.unhandled_entity",
                entity=notification.entity,
                event_id=notification.event_id,
            )
            continue

        event = await repository.record_if_new(
            provider=WebhookProvider.QUICKBOOKS,
            external_event_id=notification.event_id,
            # QB7: no raw provider JSON. Only the routing facts we need to act
            # on -- this is another company's financial data, and storing it
            # would be a retention liability with no Phase 2 consumer.
            payload={
                "entity": notification.entity,
                "operation": notification.operation,
                "external_id": notification.external_id,
                "realm_id": notification.external_company_id,
            },
            signature_valid=True,
        )
        if event is None:
            # Already seen. A duplicate delivery is a no-op -- exactly what
            # U (provider, external_event_id) exists for.
            log.info("webhook.quickbooks.duplicate", event_id=notification.event_id)
            continue

        recorded += 1
        realms[notification.external_company_id].append(str(event.id))

    # Commit BEFORE enqueuing, so a worker cannot beat the rows into existence
    # and find nothing.
    await session.commit()

    for realm_id, event_ids in realms.items():
        process_quickbooks_event.delay(realm_id=realm_id, webhook_event_ids=event_ids)

    log.info(
        "webhook.quickbooks.accepted",
        events=len(notifications),
        recorded=recorded,
        realms=len(realms),
    )
    return Response(status_code=status.HTTP_202_ACCEPTED)
