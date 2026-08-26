"""``organizations`` access.

``organizations`` carries no ``organization_id`` column -- it *is* the
organization -- so it is not covered by the org-scope lint rule and has no RLS
policy. It is protected instead by membership resolution: nothing in the API
accepts an organization id, so the only row a request can ever reach is the one
the caller's membership points at (plan 1.A).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select

from chase.core.clock import utc_now
from chase.models.organization import Organization

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class OrganizationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, organization_id: uuid.UUID) -> Organization | None:
        result = await self._session.execute(
            select(Organization).where(
                Organization.id == organization_id,
                Organization.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    def add(self, organization: Organization) -> Organization:
        self._session.add(organization)
        return organization

    async def soft_delete(self, organization: Organization) -> None:
        """Schedules deletion; never destroys a ledger on one click."""
        organization.deleted_at = utc_now()
