"""A DELIBERATELY BROKEN repository, used to prove the lint rule actually fails.

Not imported by the application, and not on the path `make lint-api` scans.
`tests/test_org_scope_lint.py` points the linter at this file and asserts a
non-zero exit.

A lint rule nobody has watched fail is a lint rule nobody knows still works, and
its failure mode is silent in exactly the direction that matters: it passes.
Every violation below is a real one this rule exists to catch.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from chase.models.membership import Membership


class BrokenMembershipRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_everything(self, limit: int) -> list[Membership]:
        # VIOLATION 1: no Membership.organization_id filter -- returns every
        #              tenant's memberships.
        # VIOLATION 2: first parameter is `limit`, not `organization_id`.
        result = await self._session.execute(select(Membership).limit(limit))
        return list(result.scalars().all())

    async def get_by_id(self, membership_id: uuid.UUID) -> Membership | None:
        # VIOLATION: an id alone is not authorization. Without the org filter this
        # is a cross-tenant read for anyone who can guess or leak a UUID.
        result = await self._session.execute(
            select(Membership).where(Membership.id == membership_id)
        )
        return result.scalar_one_or_none()

    async def count_all(self) -> int:
        # VIOLATION: the aggregate spelling. The model appears only in
        # `select_from`, which an implementation that only inspected `select(...)`
        # would miss -- and a cross-tenant COUNT still leaks another
        # organization's size.
        result = await self._session.execute(select(func.count()).select_from(Membership))
        return int(result.scalar_one())
