"""``webhook_events`` access.

Not org-owned: for several providers the organization is unresolvable at receipt
(a Clerk ``user.created`` names none), and the receiving endpoint is
authenticated by signature rather than by session, so there is no membership to
scope by. The lint rule skips it for that reason, not by oversight.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from chase.core.clock import utc_now
from chase.core.ids import new_id
from chase.models.enums import WebhookProvider, WebhookStatus
from chase.models.webhook_event import WebhookEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session


class WebhookEventRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record_if_new(
        self,
        *,
        provider: WebhookProvider,
        external_event_id: str,
        payload: dict[str, Any],
        signature_valid: bool,
    ) -> WebhookEvent | None:
        """Persist a delivery, or return ``None`` if we have seen this event id.

        ``ON CONFLICT DO NOTHING`` against ``U (provider, external_event_id)`` is
        the whole duplicate-delivery defence (DATA_MODEL 4.7). Doing this as
        SELECT-then-INSERT would leave a window in which two concurrent
        deliveries of the same event both find nothing and both enqueue -- which
        is exactly the scenario providers create when they retry on a timeout
        that the first attempt actually completed.

        ``None`` means "already processed"; the caller returns 2xx and enqueues
        nothing.
        """
        statement = (
            pg_insert(WebhookEvent)
            .values(
                id=new_id(),
                provider=provider,
                external_event_id=external_event_id,
                payload=payload,
                signature_valid=signature_valid,
                status=WebhookStatus.RECEIVED,
                attempts=0,
                received_at=utc_now(),
            )
            .on_conflict_do_nothing(
                index_elements=[WebhookEvent.provider, WebhookEvent.external_event_id]
            )
            .returning(WebhookEvent)
        )
        result = await self._session.execute(statement)
        return result.scalar_one_or_none()

    async def get(self, event_id: uuid.UUID) -> WebhookEvent | None:
        return await self._session.get(WebhookEvent, event_id)


class SyncWebhookEventRepository:
    """The worker side: claim, mark processed, mark failed."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, event_id: uuid.UUID) -> WebhookEvent | None:
        return self._session.get(WebhookEvent, event_id)

    def get_by_external_id(
        self, provider: WebhookProvider, external_event_id: str
    ) -> WebhookEvent | None:
        return self._session.execute(
            select(WebhookEvent).where(
                WebhookEvent.provider == provider,
                WebhookEvent.external_event_id == external_event_id,
            )
        ).scalar_one_or_none()

    def mark_processed(self, event: WebhookEvent) -> None:
        event.status = WebhookStatus.PROCESSED
        event.processed_at = utc_now()
        event.attempts += 1
        event.error = None

    def mark_failed(self, event: WebhookEvent, error: str) -> None:
        event.status = WebhookStatus.FAILED
        event.attempts += 1
        # Truncated: a provider stack trace in an error column is neither useful
        # nor bounded, and the full detail is already in the structured log.
        event.error = error[:2000]

    def mark_ignored(self, event: WebhookEvent, reason: str) -> None:
        """A well-formed event of a type we do not act on. Not a failure."""
        event.status = WebhookStatus.IGNORED
        event.processed_at = utc_now()
        event.attempts += 1
        event.error = reason[:2000]
