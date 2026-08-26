"""``/api/v1/organizations``.

**No ``{id}`` path parameter anywhere.** The organization is always the caller's
own, resolved from their membership. An endpoint that accepted an organization id
would need an authorization check that this design makes structurally
unnecessary (API 3) -- and structurally unnecessary is stronger than reliably
performed.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response, status

from chase.api.v1.deps import (
    ActorWithoutOrgDep,
    CurrentUserDep,
    RateLimiterDep,
    RequireAdmin,
    RequireMember,
    RequireOwner,
    SessionDep,
    SettingsDep,
    enforce_api_rate_limit,
    get_organization_service,
)
from chase.core.ratelimit import Limit
from chase.schemas.base import ErrorResponse
from chase.schemas.organization import (
    CreateOrganizationRequest,
    OnboardingStateResponse,
    OrganizationResponse,
    UpdateOrganizationRequest,
)
from chase.services.organization import OrganizationService, OrganizationSettingsUpdate

router = APIRouter(prefix="/organizations", tags=["organizations"])


@router.post(
    "",
    response_model=OrganizationResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        401: {"model": ErrorResponse},
        409: {"model": ErrorResponse, "description": "Already a member of an organization"},
        429: {"model": ErrorResponse},
    },
    summary="Create an organization; the caller becomes OWNER",
)
async def create_organization(
    payload: CreateOrganizationRequest,
    actor: ActorWithoutOrgDep,
    session: SessionDep,
    limiter: RateLimiterDep,
    settings: SettingsDep,
    service: OrganizationService = Depends(get_organization_service),
) -> OrganizationResponse:
    """A second call from the same user returns 409, not a second organization."""
    await limiter.enforce(
        f"org-create:user:{actor.require_user_id}",
        Limit.per_hour(settings.rate_limit_org_create_per_hour),
    )

    organization, _membership = await service.create(
        actor,
        name=payload.name,
        industry=payload.industry,
        timezone=payload.timezone,
        currency=payload.currency,
    )
    await session.commit()
    return OrganizationResponse.model_validate(organization)


@router.get(
    "/current",
    response_model=OrganizationResponse,
    responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="The caller's organization",
)
async def get_current_organization(
    actor: RequireMember,
    service: OrganizationService = Depends(get_organization_service),
    _: None = Depends(enforce_api_rate_limit),
) -> OrganizationResponse:
    organization = await service.get_current(actor)
    return OrganizationResponse.model_validate(organization)


@router.patch(
    "/current",
    response_model=OrganizationResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
    summary="Update organization settings [ADMIN]",
)
async def update_current_organization(
    payload: UpdateOrganizationRequest,
    actor: RequireAdmin,
    session: SessionDep,
    service: OrganizationService = Depends(get_organization_service),
    _: None = Depends(enforce_api_rate_limit),
) -> OrganizationResponse:
    organization = await service.update_settings(
        actor,
        OrganizationSettingsUpdate(
            name=payload.name,
            industry=payload.industry,
            timezone=payload.timezone,
            currency=payload.currency,
            default_tone=payload.default_tone,
            min_days_between_reminders=payload.min_days_between_reminders,
        ),
    )
    await session.commit()
    return OrganizationResponse.model_validate(organization)


@router.delete(
    "/current",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}},
    summary="Schedule organization deletion [OWNER]",
)
async def delete_current_organization(
    actor: RequireOwner,
    session: SessionDep,
    service: OrganizationService = Depends(get_organization_service),
    _: None = Depends(enforce_api_rate_limit),
) -> Response:
    """Schedules deletion; does not destroy a ledger on one click."""
    await service.schedule_deletion(actor)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/current/onboarding",
    response_model=OnboardingStateResponse,
    responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="Onboarding step state",
)
async def get_onboarding_state(
    _actor: RequireMember,
    _user: CurrentUserDep,
    __: None = Depends(enforce_api_rate_limit),
) -> OnboardingStateResponse:
    """Reaching this route at all means the organization step is done.

    The connection steps land in Phase 2; they report ``False`` rather than being
    omitted, so the client renders a truthful checklist today and needs no change
    when they start reporting ``True``.
    """
    return OnboardingStateResponse(organization_created=True, complete=True)
