"""``/api/v1/memberships`` -- members and invitations."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Response, status

from chase.api.v1.deps import (
    ActorWithoutOrgDep,
    CurrentUserDep,
    RateLimiterDep,
    RequireAdmin,
    RequireMember,
    SessionDep,
    SettingsDep,
    enforce_api_rate_limit,
    get_organization_service,
)
from chase.core.ratelimit import Limit
from chase.schemas.base import ErrorResponse
from chase.schemas.organization import (
    AcceptInvitationRequest,
    CreateInvitationRequest,
    InvitationListResponse,
    InvitationResponse,
    MembershipListResponse,
    MembershipResponse,
    UpdateMembershipRequest,
)
from chase.services.organization import OrganizationService
from chase.workers.tasks import send_invitation_email

router = APIRouter(prefix="/memberships", tags=["memberships"])


@router.get(
    "",
    response_model=MembershipListResponse,
    responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="Members of the caller's organization",
)
async def list_members(
    actor: RequireMember,
    service: OrganizationService = Depends(get_organization_service),
    _: None = Depends(enforce_api_rate_limit),
) -> MembershipListResponse:
    members = await service.list_members(actor)
    return MembershipListResponse(
        data=[MembershipResponse.model_validate(member) for member in members]
    )


@router.patch(
    "/{membership_id}",
    response_model=MembershipResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
    summary="Change a member's role [ADMIN]",
)
async def change_role(
    membership_id: uuid.UUID,
    payload: UpdateMembershipRequest,
    actor: RequireAdmin,
    session: SessionDep,
    service: OrganizationService = Depends(get_organization_service),
    _: None = Depends(enforce_api_rate_limit),
) -> MembershipResponse:
    membership = await service.change_role(actor, membership_id, payload.role)
    await session.commit()
    # Re-read through the org-scoped accessor so the response carries the user
    # relationship without relying on whatever the service happened to load.
    refreshed = await service.list_members(actor)
    match = next((m for m in refreshed if m.id == membership.id), membership)
    return MembershipResponse.model_validate(match)


@router.delete(
    "/{membership_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
    summary="Remove a member [ADMIN]",
)
async def remove_member(
    membership_id: uuid.UUID,
    actor: RequireAdmin,
    session: SessionDep,
    service: OrganizationService = Depends(get_organization_service),
    _: None = Depends(enforce_api_rate_limit),
) -> Response:
    await service.remove_member(actor, membership_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Invitations -------------------------------------------------------------


@router.post(
    "/invitations",
    response_model=InvitationResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
    summary="Invite someone by email [ADMIN]",
)
async def create_invitation(
    payload: CreateInvitationRequest,
    actor: RequireAdmin,
    session: SessionDep,
    limiter: RateLimiterDep,
    settings: SettingsDep,
    service: OrganizationService = Depends(get_organization_service),
) -> InvitationResponse:
    await limiter.enforce(
        f"invite:org:{actor.require_organization_id}",
        Limit.per_hour(settings.rate_limit_invite_per_hour),
    )

    created = await service.invite(actor, email=str(payload.email), role=payload.role)
    await session.commit()

    # Enqueue AFTER the commit. Enqueuing inside the transaction races the
    # worker: Celery can pick the task up and find no invitation row, because
    # the transaction that created it has not landed yet.
    #
    # The plaintext token is passed to the task and never persisted. This is the
    # single point at which it exists outside `service.invite`'s return value.
    send_invitation_email.delay(
        organization_id=str(created.invitation.organization_id),
        invitation_id=str(created.invitation.id),
        token=created.token.plaintext,
    )

    return InvitationResponse.model_validate(created.invitation)


@router.get(
    "/invitations",
    response_model=InvitationListResponse,
    responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="Pending invitations",
)
async def list_invitations(
    actor: RequireMember,
    service: OrganizationService = Depends(get_organization_service),
    _: None = Depends(enforce_api_rate_limit),
) -> InvitationListResponse:
    invitations = await service.list_invitations(actor)
    return InvitationListResponse(
        data=[InvitationResponse.model_validate(invitation) for invitation in invitations]
    )


@router.delete(
    "/invitations/{invitation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
    summary="Revoke an invitation [ADMIN]",
)
async def revoke_invitation(
    invitation_id: uuid.UUID,
    actor: RequireAdmin,
    session: SessionDep,
    service: OrganizationService = Depends(get_organization_service),
    _: None = Depends(enforce_api_rate_limit),
) -> Response:
    await service.revoke_invitation(actor, invitation_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/invitations/accept",
    response_model=MembershipResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse, "description": "Verified email does not match"},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
    summary="Accept an invitation",
)
async def accept_invitation(
    payload: AcceptInvitationRequest,
    actor: ActorWithoutOrgDep,
    user: CurrentUserDep,
    session: SessionDep,
    service: OrganizationService = Depends(get_organization_service),
) -> MembershipResponse:
    """Requires an authenticated session whose **verified** email matches.

    One of only two routes that legitimately run without a membership -- it is
    how a membership is acquired. The token alone is not sufficient
    authorization: it must be presented by the person it was sent to.
    """
    membership = await service.accept_invitation(actor, token=payload.token, user=user)
    await session.commit()
    await session.refresh(membership, ["user"])
    return MembershipResponse.model_validate(membership)
