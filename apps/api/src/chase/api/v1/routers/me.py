"""``/api/v1/me`` -- the boot call.

Registration, login, logout, password reset, email verification, and session
management are **Clerk's endpoints, not ours** (API 3). What remains is this:
one call that returns everything a client needs before its first paint.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from chase.api.v1.deps import (
    CurrentUserDep,
    SessionDep,
    SettingsDep,
    enforce_api_rate_limit,
)
from chase.db.session import set_organization_scope_async
from chase.repositories.memberships import MembershipRepository
from chase.schemas.base import ErrorResponse
from chase.schemas.identity import (
    EntitlementSnapshot,
    MeResponse,
    UserResponse,
)
from chase.schemas.organization import OnboardingStateResponse, OrganizationResponse

router = APIRouter(prefix="/me", tags=["identity"])


@router.get(
    "",
    response_model=MeResponse,
    responses={401: {"model": ErrorResponse}},
    summary="Chase user projection, membership, role, onboarding and entitlements",
)
async def get_me(
    user: CurrentUserDep,
    session: SessionDep,
    settings: SettingsDep,
    _: None = Depends(enforce_api_rate_limit),
) -> MeResponse:
    """The one endpoint that must work **without** a membership.

    Every other org-scoped route answers ``409 ONBOARDING_REQUIRED`` for a user
    who has not created an organization yet. This one has to answer normally,
    because it is how the client discovers that fact and decides to route to
    ``/onboarding``. So it resolves the membership itself instead of depending on
    ``get_current_membership``.
    """
    memberships = MembershipRepository(session)
    membership = await memberships.get_for_user_across_orgs(user.id)

    organization = None
    role = None
    if membership is not None:
        # Scope the session before touching org-owned data, exactly as the
        # standard dependency chain would have.
        await set_organization_scope_async(session, membership.organization_id)
        organization = membership.organization
        role = membership.role

    return MeResponse(
        user=UserResponse.model_validate(user),
        organization=(OrganizationResponse.model_validate(organization) if organization else None),
        role=role,
        onboarding=OnboardingStateResponse(
            organization_created=membership is not None,
            # Phase 2 fills these from the connections tables, which do not
            # exist yet. Reporting `complete` as "org exists" would be a lie the
            # moment QuickBooks lands, so it tracks the same value instead.
            complete=membership is not None,
        ),
        entitlements=EntitlementSnapshot(
            billing_enabled=settings.billing_enabled,
            # Phase 7 derives these from the `subscriptions` row. Until then the
            # honest answer is "no billing state exists", not a fabricated plan.
            plan=None,
            status=None,
            read_only=False,
        ),
    )
