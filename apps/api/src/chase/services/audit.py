"""``AuditService`` -- called by every mutating service, from the first commit.

Retrofitting audit coverage costs far more than starting with it, which is the
whole reason this exists in Phase 1 rather than in "hardening". A coverage test
enumerates every mutating route and fails on any that does not produce a row, so
the discipline is enforced rather than remembered.

Two rules govern what goes in ``metadata``:

* **No secrets, ever.** No tokens, no invitation plaintext, no message bodies.
  An audit log is read by support staff and exported to customers.
* **Enough to answer "what changed".** A role change records the old role and
  the new one. "membership.role_changed" alone answers nothing a month later.

Writes are appended to the caller's transaction, not committed here. An audit
row must land in the same transaction as the change it describes, or a rollback
leaves a log of something that never happened.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from chase.core.context import ActorContext
from chase.models.audit_log import AuditLog

if TYPE_CHECKING:
    from chase.repositories.audit_logs import AuditLogRepository, SyncAuditLogRepository


class AuditService:
    def __init__(self, repository: AuditLogRepository) -> None:
        self._repository = repository

    def record(
        self,
        actor: ActorContext,
        *,
        action: str,
        entity_type: str,
        entity_id: uuid.UUID | None = None,
        metadata: dict[str, Any] | None = None,
        organization_id: uuid.UUID | None = None,
    ) -> AuditLog:
        """Append one row to the caller's open transaction.

        ``organization_id`` defaults to the actor's, and is overridable for the
        one case where they differ: recording the creation of an organization
        the actor did not belong to a moment ago.
        """
        entry = AuditLog(
            organization_id=(
                organization_id if organization_id is not None else actor.organization_id
            ),
            user_id=actor.user_id,
            actor_type=actor.actor_type,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            meta=metadata or {},
            request_id=actor.request_id,
            ip=actor.ip,
        )
        return self._repository.add(entry)


class SyncAuditService:
    """The worker-side twin (ARCHITECTURE 3.3). Identical semantics."""

    def __init__(self, repository: SyncAuditLogRepository) -> None:
        self._repository = repository

    def record(
        self,
        actor: ActorContext,
        *,
        action: str,
        entity_type: str,
        entity_id: uuid.UUID | None = None,
        metadata: dict[str, Any] | None = None,
        organization_id: uuid.UUID | None = None,
    ) -> AuditLog:
        entry = AuditLog(
            organization_id=(
                organization_id if organization_id is not None else actor.organization_id
            ),
            user_id=actor.user_id,
            actor_type=actor.actor_type,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            meta=metadata or {},
            request_id=actor.request_id,
            ip=actor.ip,
        )
        return self._repository.add(entry)
