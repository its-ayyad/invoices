"""``GET /me`` and audit-log DTOs."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from chase.models.enums import ActorType, MemberRole
from chase.schemas.base import RequestModel, ResponseModel
from chase.schemas.organization import OnboardingStateResponse, OrganizationResponse


class UserResponse(ResponseModel):
    id: uuid.UUID
    email: str
    name: str
    image_url: str | None
    email_verified: bool
    created_at: datetime


class EntitlementSnapshot(ResponseModel):
    """Shipped from Phase 1 with V1 values so the client contract is stable.

    Phase 7 replaces the constants with values derived from the ``subscriptions``
    row. The field set does not change then, which is the point of declaring it
    now: no client rewrite when billing lands.
    """

    billing_enabled: bool
    plan: str | None = None
    status: str | None = None
    read_only: bool = False


class MeResponse(ResponseModel):
    """One call, because every client needs exactly this on boot (API 3).

    Merging user, membership, role, organization, onboarding state, and
    entitlements into a single response is a deliberate performance decision:
    five round trips before the first paint is what makes an app feel slow.
    """

    user: UserResponse
    organization: OrganizationResponse | None
    role: MemberRole | None
    onboarding: OnboardingStateResponse
    entitlements: EntitlementSnapshot


class UpdateMeRequest(RequestModel):
    """Chase-local preferences only.

    Name, email, and password are edited in Clerk's UI, not here -- they are
    projections, and accepting writes to them would create a second source of
    truth that the next webhook would silently overwrite.
    """

    timezone: str | None = None


class AuditLogResponse(ResponseModel):
    id: uuid.UUID
    action: str
    entity_type: str
    entity_id: uuid.UUID | None
    actor_type: ActorType
    user_id: uuid.UUID | None
    metadata: dict[str, Any]
    request_id: str | None
    created_at: datetime


class AuditLogPageResponse(ResponseModel):
    data: list[AuditLogResponse]
    next_cursor: str | None


class HealthResponse(ResponseModel):
    status: str


class ReadinessComponent(ResponseModel):
    ok: bool
    detail: str | None = None


class ReadinessResponse(ResponseModel):
    status: str
    database: ReadinessComponent
    redis: ReadinessComponent
