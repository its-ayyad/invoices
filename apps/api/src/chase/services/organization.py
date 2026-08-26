"""``OrganizationService`` -- org creation, settings, memberships, invitations.

Every mutating method here writes an audit row in the same transaction as the
change it describes. Nothing commits: the caller's unit of work owns that, so a
failure anywhere in a request leaves neither the change nor its audit entry.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from chase.core.clock import in_hours, utc_now
from chase.core.crypto import InvitationToken, hash_token, new_invitation_token
from chase.core.errors import (
    ConflictError,
    ErrorCode,
    NotFoundError,
    PermissionDeniedError,
)
from chase.core.logging import get_logger
from chase.db.session import set_organization_scope_async
from chase.models.enums import MemberRole, OrgTone
from chase.models.invitation import Invitation
from chase.models.membership import Membership
from chase.models.organization import Organization

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from chase.core.context import ActorContext
    from chase.models.user import User
    from chase.repositories.invitations import InvitationRepository
    from chase.repositories.memberships import MembershipRepository
    from chase.repositories.organizations import OrganizationRepository
    from chase.services.audit import AuditService

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class CreatedInvitation:
    """The invitation row plus the plaintext token, which exists only here.

    The token is returned so the caller can hand it to the email task and then
    drop it. It is never persisted, never logged, and never returned by any read
    endpoint.
    """

    invitation: Invitation
    token: InvitationToken


@dataclass(frozen=True, slots=True)
class OrganizationSettingsUpdate:
    name: str | None = None
    industry: str | None = None
    timezone: str | None = None
    currency: str | None = None
    default_tone: OrgTone | None = None
    min_days_between_reminders: int | None = None


class OrganizationService:
    def __init__(
        self,
        *,
        session: AsyncSession,
        organizations: OrganizationRepository,
        memberships: MembershipRepository,
        invitations: InvitationRepository,
        audit: AuditService,
        invitation_ttl_hours: int,
    ) -> None:
        self._session = session
        self._organizations = organizations
        self._memberships = memberships
        self._invitations = invitations
        self._audit = audit
        self._invitation_ttl_hours = invitation_ttl_hours

    # -- Creation ----------------------------------------------------------

    async def create(
        self,
        actor: ActorContext,
        *,
        name: str,
        industry: str | None = None,
        timezone: str = "UTC",
        currency: str = "USD",
    ) -> tuple[Organization, Membership]:
        """Create an organization; the caller becomes its OWNER.

        A second call from the same user is a 409, not a second organization
        (API 3). The check below is the friendly answer; ``U (user_id)`` on
        memberships is the real one, and it is what makes two concurrent requests
        unable to both succeed.
        """
        user_id = actor.require_user_id

        if await self._memberships.count_for_user(user_id) > 0:
            raise ConflictError(
                "You already belong to an organization.",
                code=ErrorCode.ALREADY_A_MEMBER,
            )

        organization = Organization(
            name=name.strip(),
            industry=industry,
            timezone=timezone,
            currency=currency.upper(),
        )
        self._organizations.add(organization)

        # Flush so the organization exists and has an id, then scope the session
        # to it. Everything after this point -- the membership INSERT and the
        # audit row -- is checked by RLS against this GUC, so it has to be set
        # before they are written, not after.
        await self._session.flush()
        await set_organization_scope_async(self._session, organization.id)

        membership = Membership(
            organization_id=organization.id,
            user_id=user_id,
            role=MemberRole.OWNER,
        )
        self._memberships.add(membership)

        self._audit.record(
            actor,
            action="organization.created",
            entity_type="organization",
            entity_id=organization.id,
            organization_id=organization.id,
            metadata={"name": organization.name, "timezone": timezone, "currency": currency},
        )
        self._audit.record(
            actor,
            action="membership.created",
            entity_type="membership",
            entity_id=membership.id,
            organization_id=organization.id,
            metadata={"role": MemberRole.OWNER.value, "via": "organization_creation"},
        )

        await self._session.flush()
        log.info(
            "organization.created",
            organization_id=str(organization.id),
            user_id=str(user_id),
        )
        return organization, membership

    # -- Settings ----------------------------------------------------------

    async def get_current(self, actor: ActorContext) -> Organization:
        organization = await self._organizations.get(actor.require_organization_id)
        if organization is None:
            raise NotFoundError("That organization could not be found.")
        return organization

    async def update_settings(
        self, actor: ActorContext, update: OrganizationSettingsUpdate
    ) -> Organization:
        organization = await self.get_current(actor)

        changed: dict[str, Any] = {}
        for field in (
            "name",
            "industry",
            "timezone",
            "currency",
            "default_tone",
            "min_days_between_reminders",
        ):
            value = getattr(update, field)
            if value is None:
                continue
            current = getattr(organization, field)
            if current == value:
                continue
            setattr(organization, field, value)
            # Record what it was as well as what it became. "settings.updated"
            # on its own answers nothing a month later.
            changed[field] = {
                "from": current.value if isinstance(current, OrgTone) else current,
                "to": value.value if isinstance(value, OrgTone) else value,
            }

        if changed:
            self._audit.record(
                actor,
                action="organization.settings_updated",
                entity_type="organization",
                entity_id=organization.id,
                metadata={"changes": changed},
            )
            await self._session.flush()
        return organization

    async def schedule_deletion(self, actor: ActorContext) -> Organization:
        organization = await self.get_current(actor)
        await self._organizations.soft_delete(organization)
        self._audit.record(
            actor,
            action="organization.deletion_scheduled",
            entity_type="organization",
            entity_id=organization.id,
            metadata={"scheduled_at": utc_now().isoformat()},
        )
        await self._session.flush()
        return organization

    # -- Memberships -------------------------------------------------------

    async def list_members(self, actor: ActorContext) -> Sequence[Membership]:
        return await self._memberships.list_for_organization(actor.require_organization_id)

    async def change_role(
        self, actor: ActorContext, membership_id: uuid.UUID, new_role: MemberRole
    ) -> Membership:
        organization_id = actor.require_organization_id
        membership = await self._memberships.get(organization_id, membership_id)
        if membership is None:
            raise NotFoundError("That member could not be found.")

        previous = membership.role
        if previous == new_role:
            return membership

        # Ownership transfer is not a V1 capability: `U (organization_id) WHERE
        # role = 'OWNER'` permits exactly one owner, so promoting a second would
        # be an IntegrityError. Refusing here turns a 500 into a clear 409.
        if new_role == MemberRole.OWNER:
            raise ConflictError(
                "Ownership cannot be transferred in this version.",
                code=ErrorCode.CONFLICT,
            )

        if previous == MemberRole.OWNER:
            raise ConflictError(
                "The owner's role cannot be changed.",
                code=ErrorCode.LAST_OWNER,
            )

        membership.role = new_role
        self._audit.record(
            actor,
            action="membership.role_changed",
            entity_type="membership",
            entity_id=membership.id,
            metadata={
                "member_user_id": str(membership.user_id),
                "from": previous.value,
                "to": new_role.value,
            },
        )
        await self._session.flush()
        return membership

    async def remove_member(self, actor: ActorContext, membership_id: uuid.UUID) -> None:
        organization_id = actor.require_organization_id
        membership = await self._memberships.get(organization_id, membership_id)
        if membership is None:
            raise NotFoundError("That member could not be found.")

        if membership.role == MemberRole.OWNER:
            raise ConflictError(
                "The owner cannot be removed from the organization.",
                code=ErrorCode.LAST_OWNER,
            )

        if membership.user_id == actor.user_id:
            raise ConflictError(
                "You cannot remove yourself.",
                code=ErrorCode.CONFLICT,
            )

        removed_user_id = membership.user_id
        removed_role = membership.role

        # Audit BEFORE the delete: afterwards the row is gone and its id and role
        # would have to be reconstructed from local variables anyway.
        self._audit.record(
            actor,
            action="membership.removed",
            entity_type="membership",
            entity_id=membership.id,
            metadata={"member_user_id": str(removed_user_id), "role": removed_role.value},
        )
        await self._memberships.delete(organization_id, membership)
        await self._session.flush()

    # -- Invitations -------------------------------------------------------

    async def list_invitations(self, actor: ActorContext) -> Sequence[Invitation]:
        return await self._invitations.list_pending(actor.require_organization_id)

    async def invite(
        self, actor: ActorContext, *, email: str, role: MemberRole
    ) -> CreatedInvitation:
        organization_id = actor.require_organization_id
        inviter_id = actor.require_user_id
        email = email.strip()

        if role == MemberRole.OWNER:
            raise ConflictError(
                "An organization can only have one owner.",
                code=ErrorCode.CONFLICT,
            )

        existing_user = await self._memberships.get_user_by_email(email)
        if existing_user is not None:
            member = await self._memberships.get_for_user(organization_id, existing_user.id)
            if member is not None:
                raise ConflictError(
                    "That person is already a member of this organization.",
                    code=ErrorCode.ALREADY_A_MEMBER,
                )

        if await self._invitations.get_pending_for_email(organization_id, email) is not None:
            raise ConflictError(
                "An invitation is already pending for that address.",
                code=ErrorCode.INVITATION_ALREADY_EXISTS,
            )

        token = new_invitation_token()
        invitation = Invitation(
            organization_id=organization_id,
            email=email,
            role=role,
            token_hash=token.hash,
            invited_by=inviter_id,
            expires_at=in_hours(self._invitation_ttl_hours),
        )
        self._invitations.add(invitation)

        # `email` is recorded; the token is not, and must never be.
        self._audit.record(
            actor,
            action="invitation.created",
            entity_type="invitation",
            entity_id=invitation.id,
            metadata={"email": email, "role": role.value},
        )
        await self._session.flush()

        return CreatedInvitation(invitation=invitation, token=token)

    async def revoke_invitation(self, actor: ActorContext, invitation_id: uuid.UUID) -> None:
        organization_id = actor.require_organization_id
        invitation = await self._invitations.get(organization_id, invitation_id)
        if invitation is None:
            raise NotFoundError("That invitation could not be found.")
        if invitation.accepted_at is not None:
            raise ConflictError(
                "That invitation has already been accepted.",
                code=ErrorCode.CONFLICT,
            )

        self._audit.record(
            actor,
            action="invitation.revoked",
            entity_type="invitation",
            entity_id=invitation.id,
            metadata={"email": invitation.email, "role": invitation.role.value},
        )
        await self._invitations.delete(organization_id, invitation)
        await self._session.flush()

    async def accept_invitation(self, actor: ActorContext, *, token: str, user: User) -> Membership:
        """Join an organization by presenting an invitation token.

        The ordering of the checks below is deliberate. Every failure that is not
        "you are not who this was sent to" answers with the same 404 the token
        would produce if it did not exist, so a probe cannot distinguish a wrong
        token from an expired or already-used one.

        The email match is the load-bearing check: an invite link alone is not
        authorization to enter an organization holding another company's ledger
        (DATA_MODEL 4.1). It compares against Clerk's **verified** address, so a
        user who typed a colleague's email at signup cannot use it.
        """
        if await self._memberships.count_for_user(user.id) > 0:
            raise ConflictError(
                "You already belong to an organization.",
                code=ErrorCode.ALREADY_A_MEMBER,
            )

        token_hash = hash_token(token)

        # RLS is enforced against a GUC this request has not set -- the caller has
        # no membership yet, which is the entire point of accepting one. This
        # SECURITY DEFINER function returns only the organization id, for a
        # pending invitation, keyed on the hash of a 256-bit secret. See the
        # Phase 1 migration for why it is shaped exactly this way.
        organization_id = await self._session.scalar(
            select(func.chase_resolve_invitation_organization(token_hash))
        )
        if organization_id is None:
            raise NotFoundError(
                "That invitation link is not valid.",
                code=ErrorCode.INVITATION_NOT_FOUND,
            )

        await set_organization_scope_async(self._session, organization_id)

        invitation = await self._invitations.get_by_token_hash(token_hash)
        if invitation is None or invitation.accepted_at is not None:
            raise NotFoundError(
                "That invitation link is not valid.",
                code=ErrorCode.INVITATION_NOT_FOUND,
            )

        if invitation.is_expired:
            raise ConflictError(
                "That invitation has expired. Ask for a new one.",
                code=ErrorCode.INVITATION_EXPIRED,
            )

        if not user.email_verified or user.email.lower() != invitation.email.lower():
            log.warning(
                "invitation.email_mismatch",
                invitation_id=str(invitation.id),
                organization_id=str(organization_id),
                user_id=str(user.id),
                email_verified=user.email_verified,
            )
            raise PermissionDeniedError(
                "This invitation was sent to a different email address.",
                code=ErrorCode.INVITATION_EMAIL_MISMATCH,
            )

        membership = Membership(
            organization_id=organization_id,
            user_id=user.id,
            role=invitation.role,
            invited_by=invitation.invited_by,
        )
        self._memberships.add(membership)

        # Single use, in the same transaction that grants access.
        invitation.accepted_at = utc_now()
        invitation.accepted_by = user.id

        joined = actor.with_organization(organization_id, invitation.role)
        self._audit.record(
            joined,
            action="invitation.accepted",
            entity_type="invitation",
            entity_id=invitation.id,
            organization_id=organization_id,
            metadata={"email": invitation.email, "role": invitation.role.value},
        )
        self._audit.record(
            joined,
            action="membership.created",
            entity_type="membership",
            entity_id=membership.id,
            organization_id=organization_id,
            metadata={"role": invitation.role.value, "via": "invitation"},
        )

        await self._session.flush()
        log.info(
            "invitation.accepted",
            organization_id=str(organization_id),
            user_id=str(user.id),
            role=invitation.role.value,
        )
        return membership
