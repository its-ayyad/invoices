"""Phase 1 tasks: Clerk event processing, invitation email, JWKS refresh.

No domain tasks beyond these exist yet -- sync, recommendation, and send jobs
arrive with the phases that need them.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from chase.config import get_settings
from chase.core.context import ActorContext
from chase.core.jwks import JwksCache
from chase.core.logging import get_logger
from chase.core.redis import create_redis
from chase.db.session import sync_session_scope
from chase.models.enums import WebhookProvider, WebhookStatus
from chase.providers.system_email import SystemEmail, get_system_email_provider
from chase.repositories.audit_logs import SyncAuditLogRepository
from chase.repositories.invitations import SyncInvitationRepository
from chase.repositories.users import SyncUserRepository
from chase.repositories.webhook_events import SyncWebhookEventRepository
from chase.services.audit import SyncAuditService
from chase.workers.celery_app import celery_app

log = get_logger(__name__)


@celery_app.task(name="chase.workers.tasks.process_clerk_event", bind=True)
def process_clerk_event(self: Any, webhook_event_id: str) -> str:
    """Apply one verified Clerk event to the ``users`` projection.

    The HTTP handler already verified the signature and persisted the row; this
    task never re-checks a signature and never trusts an unverified payload,
    because it only ever reads rows the handler wrote.

    Idempotent twice over: the event row is only enqueued once
    (``U (provider, external_event_id)``), and the upsert it performs converges
    on the same row no matter how many times it runs. That matters because
    ``task_acks_late`` means a worker killed mid-task will see this again.
    """
    event_id = uuid.UUID(webhook_event_id)

    with sync_session_scope() as session:
        events = SyncWebhookEventRepository(session)
        event = events.get(event_id)

        if event is None:
            log.error("clerk_event.missing", webhook_event_id=webhook_event_id)
            return "missing"

        if event.status == WebhookStatus.PROCESSED:
            log.info("clerk_event.already_processed", webhook_event_id=webhook_event_id)
            return "already_processed"

        if event.provider is not WebhookProvider.CLERK or not event.signature_valid:
            # Defence in depth: this row should be unreachable from here.
            events.mark_failed(event, "not a signature-verified Clerk event")
            session.commit()
            log.error("clerk_event.unverified", webhook_event_id=webhook_event_id)
            return "unverified"

        payload: dict[str, Any] = event.payload or {}
        event_type = str(payload.get("type", ""))
        data: dict[str, Any] = payload.get("data") or {}
        clerk_user_id = data.get("id")

        if not isinstance(clerk_user_id, str) or not clerk_user_id:
            events.mark_failed(event, "payload carries no user id")
            session.commit()
            log.error("clerk_event.no_user_id", webhook_event_id=webhook_event_id)
            return "invalid"

        users = SyncUserRepository(session)
        audit = SyncAuditService(SyncAuditLogRepository(session))
        actor = ActorContext.webhook(request_id=str(event.id))

        match event_type:
            case "user.created" | "user.updated":
                user = users.upsert_from_clerk(
                    clerk_user_id=clerk_user_id,
                    email=_primary_email(data),
                    name=_display_name(data),
                    image_url=data.get("image_url") or data.get("profile_image_url"),
                    email_verified=_primary_email_verified(data),
                )
                audit.record(
                    actor,
                    action=f"user.{'created' if event_type == 'user.created' else 'updated'}",
                    entity_type="user",
                    entity_id=user.id,
                    metadata={"source": "clerk_webhook", "clerk_user_id": clerk_user_id},
                )

            case "user.deleted":
                deactivated = users.mark_deactivated(clerk_user_id)
                if deactivated is None:
                    # Clerk deleted a user we never projected. Not an error --
                    # they may have signed up and deleted without ever reaching
                    # an authenticated endpoint.
                    events.mark_ignored(event, "no local projection for deleted user")
                    session.commit()
                    return "ignored"
                audit.record(
                    actor,
                    action="user.deactivated",
                    entity_type="user",
                    entity_id=deactivated.id,
                    metadata={"source": "clerk_webhook", "clerk_user_id": clerk_user_id},
                )

            case _:
                events.mark_ignored(event, f"unhandled event type {event_type}")
                session.commit()
                return "ignored"

        events.mark_processed(event)
        session.commit()
        log.info(
            "clerk_event.processed",
            webhook_event_id=webhook_event_id,
            event_type=event_type,
        )
        return "processed"


@celery_app.task(name="chase.workers.tasks.send_invitation_email", bind=True)
def send_invitation_email(self: Any, organization_id: str, invitation_id: str, token: str) -> str:
    """Send one invitation.

    The plaintext token arrives as an argument and is never written to the
    database or to a log line. It is interpolated into the link and then dropped
    -- the row already holds only its SHA-256.

    The session is scoped to the organization, without which RLS would return no
    invitation and the task would report success having sent nothing.
    """
    org_uuid = uuid.UUID(organization_id)

    with sync_session_scope(org_uuid) as session:
        invitation = SyncInvitationRepository(session).get(org_uuid, uuid.UUID(invitation_id))
        if invitation is None:
            log.error(
                "invitation_email.missing",
                invitation_id=invitation_id,
                organization_id=organization_id,
            )
            return "missing"
        if invitation.accepted_at is not None:
            log.info("invitation_email.already_accepted", invitation_id=invitation_id)
            return "already_accepted"

        recipient = invitation.email
        organization_name = invitation.organization.name
        expires_at = invitation.expires_at

    settings = get_settings()
    link = f"{settings.app_url.rstrip('/')}/invitations/accept?token={token}"

    message = SystemEmail(
        to=recipient,
        subject=f"You have been invited to {organization_name} on Chase",
        text_body=(
            f"You have been invited to join {organization_name} on Chase.\n\n"
            f"Accept the invitation:\n{link}\n\n"
            f"This link expires on {expires_at:%d %B %Y at %H:%M UTC} and can be "
            f"used once.\n\n"
            f"If you were not expecting this, you can ignore this email.\n"
        ),
    )

    provider = get_system_email_provider(settings)
    # A leaf network call with no database work around it, so bridging to async
    # here is safe -- unlike running async SQLAlchemy in a prefork worker.
    asyncio.run(provider.send(message))

    log.info(
        "invitation_email.sent",
        invitation_id=invitation_id,
        organization_id=organization_id,
        provider=provider.name,
    )
    return "sent"


@celery_app.task(name="chase.workers.tasks.refresh_clerk_jwks", bind=True)
def refresh_clerk_jwks(self: Any) -> int:
    """Keep the JWKS cache warm so no request pays for a fetch (API 1.2)."""
    settings = get_settings()
    if not settings.clerk_issuer:
        log.info("jwks.refresh_skipped", reason="clerk_issuer_not_configured")
        return 0

    async def _refresh() -> int:
        redis = create_redis(settings.redis_url)
        try:
            cache = JwksCache(
                redis=redis,
                jwks_url=settings.jwks_url,
                cache_seconds=settings.clerk_jwks_cache_seconds,
            )
            return await cache.refresh()
        finally:
            await redis.aclose()

    return asyncio.run(_refresh())


# --- Clerk payload readers ---------------------------------------------------
#
# Clerk sends an array of email addresses plus the id of the primary one. Taking
# `email_addresses[0]` is a real bug: the first entry is not necessarily the
# primary, and an invitation match against a secondary address would let someone
# accept an invitation sent to a colleague.


def _primary_email(data: dict[str, Any]) -> str:
    primary_id = data.get("primary_email_address_id")
    addresses = data.get("email_addresses") or []
    for entry in addresses:
        if isinstance(entry, dict) and entry.get("id") == primary_id:
            return str(entry.get("email_address") or "")
    return ""


def _primary_email_verified(data: dict[str, Any]) -> bool:
    primary_id = data.get("primary_email_address_id")
    for entry in data.get("email_addresses") or []:
        if isinstance(entry, dict) and entry.get("id") == primary_id:
            verification = entry.get("verification") or {}
            return bool(verification.get("status") == "verified")
    return False


def _display_name(data: dict[str, Any]) -> str:
    first = data.get("first_name") or ""
    last = data.get("last_name") or ""
    name = f"{first} {last}".strip()
    return name or str(data.get("username") or "")
