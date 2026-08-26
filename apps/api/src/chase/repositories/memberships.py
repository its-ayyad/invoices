"""``memberships`` access -- org-scoped.

Every method that reads or writes an org-owned row takes ``organization_id`` as a
**mandatory first positional argument**. Not a keyword. Not a default. Not
derived inside from something else (SECURITY 3, layer 1). A caller physically
cannot forget it, and ``tools/lint_org_scope.py`` fails CI if a query in this
package omits the corresponding filter.

The two exceptions in this file are named for what they are:
``get_for_user_across_orgs`` and ``count_for_user`` answer "which organization
does this user belong to?", which is the question org resolution asks *before*
an organization is known. Scoping them would be circular.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from chase.models.enums import MemberRole
from chase.models.membership import Membership
from chase.models.user import User

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession


class MembershipRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_for_organization(self, organization_id: uuid.UUID) -> Sequence[Membership]:
        result = await self._session.execute(
            select(Membership)
            .where(Membership.organization_id == organization_id)
            .options(selectinload(Membership.user))
            .order_by(Membership.created_at)
        )
        return result.scalars().all()

    async def get(self, organization_id: uuid.UUID, membership_id: uuid.UUID) -> Membership | None:
        result = await self._session.execute(
            select(Membership)
            .where(
                Membership.organization_id == organization_id,
                Membership.id == membership_id,
            )
            .options(selectinload(Membership.user))
        )
        return result.scalar_one_or_none()

    async def get_for_user(
        self, organization_id: uuid.UUID, user_id: uuid.UUID
    ) -> Membership | None:
        result = await self._session.execute(
            select(Membership).where(
                Membership.organization_id == organization_id,
                Membership.user_id == user_id,
            )
        )
        return result.scalar_one_or_none()

    async def count_owners(self, organization_id: uuid.UUID) -> int:
        result = await self._session.execute(
            select(func.count())
            .select_from(Membership)
            .where(
                Membership.organization_id == organization_id,
                Membership.role == MemberRole.OWNER,
            )
        )
        return int(result.scalar_one())

    def add(self, membership: Membership) -> Membership:
        self._session.add(membership)
        return membership

    async def delete(self, organization_id: uuid.UUID, membership: Membership) -> None:
        # The caller already loaded this row through an org-scoped accessor, but
        # asserting rather than trusting costs one comparison and closes the gap
        # where a future caller passes a row fetched some other way.
        if membership.organization_id != organization_id:
            raise ValueError("membership does not belong to the given organization")
        await self._session.delete(membership)

    # -- Deliberately unscoped: these answer "which org?", so they precede it --

    # lint-org-scope: unscoped -- this query ANSWERS "which organization?", so it
    # cannot be scoped by one; user_id comes from a verified JWT sub
    async def get_for_user_across_orgs(self, user_id: uuid.UUID) -> Membership | None:
        """The org-resolution query (API 1.3).

        Returns at most one row by construction: ``U (user_id)`` on memberships
        enforces one organization per user in V1. When multi-org lands, this is
        the single function that changes.

        Runs before any organization is known, so it cannot be org-scoped -- and
        it is safe precisely because ``user_id`` comes from a verified JWT
        ``sub``, never from client-supplied input.
        """
        result = await self._session.execute(
            select(Membership)
            .where(Membership.user_id == user_id)
            .options(selectinload(Membership.organization))
        )
        return result.scalar_one_or_none()

    # lint-org-scope: unscoped -- counts a USER's memberships to enforce the
    # one-org-per-user rule; scoping it to one org would defeat its purpose
    async def count_for_user(self, user_id: uuid.UUID) -> int:
        result = await self._session.execute(
            select(func.count()).select_from(Membership).where(Membership.user_id == user_id)
        )
        return int(result.scalar_one())

    async def get_user_by_email(self, email: str) -> User | None:
        """Used by invitation flows. ``users`` is not org-owned."""
        result = await self._session.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()
