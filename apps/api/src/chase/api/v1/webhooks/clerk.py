"""``POST /api/v1/webhooks/clerk`` -- verify, persist, enqueue, 2xx. Nothing else.

Three properties, each of which is a Phase 1 exit criterion:

**Unauthenticated by session, authenticated by signature.** A forged webhook must
not be able to create or alter a user. Svix verification runs on the **raw body**
before anything is parsed -- re-serializing parsed JSON produces different bytes
and the signature would never match, so the raw bytes are read first and used for
both verification and persistence.

**Idempotent.** A replay with the same Svix event id produces exactly one
processed event, enforced by ``U (provider, external_event_id)`` rather than by
inspecting domain state.

**Enqueue-only.** The handler does no domain work and returns in single-digit
milliseconds. Clerk's delivery timeout is short, and a handler that did the work
inline would time out, be retried, and do the work twice.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request, Response, status
from svix.webhooks import Webhook, WebhookVerificationError

from chase.api.v1.deps import SessionDep, SettingsDep
from chase.core.logging import get_logger
from chase.models.enums import WebhookProvider
from chase.repositories.webhook_events import WebhookEventRepository
from chase.workers.tasks import process_clerk_event

log = get_logger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

# The event types we act on. Anything else is recorded and marked IGNORED --
# recorded, because "Clerk started sending us something new" is worth being able
# to see, and ignoring silently makes that invisible.
HANDLED_EVENT_TYPES = frozenset({"user.created", "user.updated", "user.deleted"})

MAX_BODY_BYTES = 1_048_576  # 1 MiB; Clerk payloads are a few KB at most.


@router.post(
    "/clerk",
    status_code=status.HTTP_202_ACCEPTED,
    include_in_schema=False,
    summary="Clerk webhook consumer (Svix-signed)",
)
async def clerk_webhook(request: Request, session: SessionDep, settings: SettingsDep) -> Response:
    raw_body = await request.body()

    if len(raw_body) > MAX_BODY_BYTES:
        log.warning("webhook.clerk.body_too_large", size=len(raw_body))
        return Response(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

    secret = settings.clerk_webhook_secret.get_secret_value()
    if not secret:
        # Fail closed. An unconfigured secret must never mean "accept anything";
        # boot validation already refuses to start a non-local environment
        # without it, so this only fires in a misconfigured local setup.
        log.error("webhook.clerk.no_secret_configured")
        return Response(status_code=status.HTTP_401_UNAUTHORIZED)

    try:
        # svix 2.x API change (plan finding 8, confirmed empirically 2026-08-24):
        # `Webhook.verify` returns **None** and raises on failure. In svix 1.x it
        # returned the parsed payload, which is what every published Clerk
        # snippet still shows. Assigning its result and treating it as a dict
        # yields `None`, and the handler then silently processes an empty event.
        #
        # It verifies the timestamp and the HMAC over the RAW bytes, so parsing
        # has to happen after -- and from those same bytes.
        Webhook(secret).verify(raw_body, dict(request.headers))
    except WebhookVerificationError:
        # Logged with the source IP, never with the body (API 3).
        log.warning(
            "webhook.clerk.invalid_signature",
            source_ip=request.client.host if request.client else None,
        )
        return Response(status_code=status.HTTP_401_UNAUTHORIZED)

    try:
        payload: dict[str, Any] = json.loads(raw_body)
    except ValueError:
        log.warning("webhook.clerk.malformed_json")
        return Response(status_code=status.HTTP_400_BAD_REQUEST)

    if not isinstance(payload, dict):
        log.warning("webhook.clerk.unexpected_payload_shape")
        return Response(status_code=status.HTTP_400_BAD_REQUEST)

    event_id = request.headers.get("svix-id")
    if not event_id:
        log.warning("webhook.clerk.missing_event_id")
        return Response(status_code=status.HTTP_400_BAD_REQUEST)

    event_type = str(payload.get("type", ""))

    repository = WebhookEventRepository(session)
    event = await repository.record_if_new(
        provider=WebhookProvider.CLERK,
        external_event_id=event_id,
        payload=payload,
        signature_valid=True,
    )
    await session.commit()

    if event is None:
        # Already seen. A duplicate delivery is a no-op, and 202 keeps Clerk from
        # retrying something we have already handled.
        log.info("webhook.clerk.duplicate", event_id=event_id, event_type=event_type)
        return Response(status_code=status.HTTP_202_ACCEPTED)

    if event_type in HANDLED_EVENT_TYPES:
        # Enqueued after the commit, so the worker cannot beat the row into
        # existence and find nothing.
        process_clerk_event.delay(webhook_event_id=str(event.id))
    else:
        log.info("webhook.clerk.unhandled_type", event_id=event_id, event_type=event_type)

    return Response(status_code=status.HTTP_202_ACCEPTED)
