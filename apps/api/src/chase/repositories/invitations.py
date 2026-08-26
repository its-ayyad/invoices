"""``invitations`` access -- org-scoped, with one deliberate exception.

``get_by_token_hash`` is unscoped, and that is correct rather than an oversight:
acceptance happens *before* the accepting user has any membership, so there is no
organization to scope by. The lookup is by the SHA-256 of a 256-bit token, which
is itself the authorization to see that one row -- and the service still refuses
the invitation unless the caller's Clerk-verified email matches it.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select

from chase.models.invitation import Invitation

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session


class InvitationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_pending(self, organization_id: uuid.UUID) -> Sequence[Invitation]:
        result = await self._session.execute(
            select(Invitation)
            .where(
                Invitation.organization_id == organization_id,
                Invitation.accepted_at.is_(None),
            )
            .order_by(Invitation.created_at.desc())
        )
        return result.scalars().all()

    async def get(self, organization_id: uuid.UUID, invitation_id: uuid.UUID) -> Invitation | None:
        result = await self._session.execute(
            select(Invitation).where(
                Invitation.organization_id == organization_id,
                Invitation.id == invitation_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_pending_for_email(
        self, organization_id: uuid.UUID, email: str
    ) -> Invitation | None:
        result = await self._session.execute(
            select(Invitation).where(
                Invitation.organization_id == organization_id,
                Invitation.email == email,
                Invitation.accepted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    def add(self, invitation: Invitation) -> Invitation:
        self._session.add(invitation)
        return invitation

    async def delete(self, organization_id: uuid.UUID, invitation: Invitation) -> None:
        if invitation.organization_id != organization_id:
            raise ValueError("invitation does not belong to the given organization")
        await self._session.delete(invitation)

    # -- Deliberately unscoped: acceptance precedes membership -----------------

    # lint-org-scope: unscoped -- acceptance precedes membership; the token hash
    # IS the credential, and the service still enforces the verified-email match
    async def get_by_token_hash(self, token_hash: str) -> Invitation | None:
        """Look an invitation up by the hash of its token.

        Unscoped by necessity. The token hash is the credential; the service
        layer then enforces expiry, single use, and the verified-email match
        before anything is created.
        """
        result = await self._session.execute(
            select(Invitation).where(Invitation.token_hash == token_hash)
        )
        return result.scalar_one_or_none()


class SyncInvitationRepository:
    """What the invitation-email task needs (ARCHITECTURE 3.3)."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, organization_id: uuid.UUID, invitation_id: uuid.UUID) -> Invitation | None:
        return self._session.execute(
            select(Invitation).where(
                Invitation.organization_id == organization_id,
                Invitation.id == invitation_id,
            )
        ).scalar_one_or_none()
