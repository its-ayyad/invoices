"""``ActorContext`` -- the only thing a service ever learns about the caller.

Services never see a ``Request``, a header, or a cookie (ARCHITECTURE 5). They
take this object plus typed arguments, which is what makes every service method
callable identically from an HTTP handler and from a Celery task. A service that
reached for ``request.headers`` would be untestable from a worker and would tie
business logic to a transport.

``organization_id`` is resolved server-side from the caller's membership. There
is no ``X-Organization-Id`` header in this API and no org identifier in any path
or body (API 2), so nothing a client sends can influence it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace

from chase.models.enums import ROLE_RANK, ActorType, MemberRole


@dataclass(frozen=True, slots=True)
class ActorContext:
    user_id: uuid.UUID | None
    organization_id: uuid.UUID | None
    role: MemberRole | None
    request_id: str
    actor_type: ActorType = ActorType.USER
    ip: str | None = None

    @classmethod
    def system(cls, request_id: str, organization_id: uuid.UUID | None = None) -> ActorContext:
        """A scheduled job or an internal process. No user, no role."""
        return cls(
            user_id=None,
            organization_id=organization_id,
            role=None,
            request_id=request_id,
            actor_type=ActorType.SYSTEM,
        )

    @classmethod
    def webhook(cls, request_id: str, organization_id: uuid.UUID | None = None) -> ActorContext:
        """An authenticated-by-signature provider callback."""
        return cls(
            user_id=None,
            organization_id=organization_id,
            role=None,
            request_id=request_id,
            actor_type=ActorType.WEBHOOK,
        )

    def with_organization(self, organization_id: uuid.UUID, role: MemberRole) -> ActorContext:
        return replace(self, organization_id=organization_id, role=role)

    def has_at_least(self, minimum: MemberRole) -> bool:
        """Role comparison, in one place.

        Roles are ranked rather than compared as strings so that "ADMIN or above"
        is expressible. The rank lives in Python, not in the column: storing an
        integer would make inserting a role in the middle a data migration.
        """
        if self.role is None:
            return False
        return ROLE_RANK[self.role] >= ROLE_RANK[minimum]

    @property
    def require_user_id(self) -> uuid.UUID:
        if self.user_id is None:
            raise RuntimeError("ActorContext has no user; this path requires an authenticated user")
        return self.user_id

    @property
    def require_organization_id(self) -> uuid.UUID:
        if self.organization_id is None:
            raise RuntimeError("ActorContext has no organization; org resolution did not run")
        return self.organization_id
