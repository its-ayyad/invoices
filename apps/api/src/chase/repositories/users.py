"""``users`` access.

``users`` is **not** org-owned -- a user exists before any organization does, and
the ``U (user_id)`` constraint on memberships means the relationship is resolved
the other way round. So no method here takes ``organization_id``, and the
org-scope lint rule correctly ignores this file.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from chase.core.clock import utc_now
from chase.core.ids import new_id
from chase.models.user import User

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, user_id: uuid.UUID) -> User | None:
        return await self._session.get(User, user_id)

    async def get_by_clerk_id(self, clerk_user_id: str) -> User | None:
        result = await self._session.execute(
            select(User).where(User.clerk_user_id == clerk_user_id)
        )
        return result.scalar_one_or_none()

    async def get_by_email(self, email: str) -> User | None:
        # CITEXT makes this comparison case-insensitive in the database, so no
        # `.lower()` normalisation is needed -- or wanted, since normalising in
        # Python and not in SQL is how two code paths start disagreeing.
        result = await self._session.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()

    async def upsert_from_clerk(
        self,
        *,
        clerk_user_id: str,
        email: str,
        name: str,
        image_url: str | None,
        email_verified: bool,
    ) -> User:
        """Idempotent projection write, shared by both paths that maintain it.

        The Clerk webhook and the just-in-time upsert on first authenticated
        request converge here (DATA_MODEL 4.1). ``ON CONFLICT (clerk_user_id) DO
        UPDATE`` is what makes their ordering irrelevant: a first login that
        beats the ``user.created`` webhook by seconds must not produce a 500, and
        the webhook arriving afterwards must not produce a second row.

        ``id`` is only used when the INSERT wins; on conflict the existing row's
        id is preserved, so foreign keys from audit logs stay valid.
        """
        now = utc_now()
        statement = (
            pg_insert(User)
            .values(
                id=new_id(),
                clerk_user_id=clerk_user_id,
                email=email,
                name=name,
                image_url=image_url,
                email_verified=email_verified,
                clerk_synced_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[User.clerk_user_id],
                set_={
                    "email": email,
                    "name": name,
                    "image_url": image_url,
                    "email_verified": email_verified,
                    "clerk_synced_at": now,
                    "updated_at": now,
                },
            )
            .returning(User)
        )
        result = await self._session.execute(statement)
        return result.scalar_one()

    async def ensure_from_claims(
        self,
        *,
        clerk_user_id: str,
        email: str | None,
        name: str,
        image_url: str | None,
        email_verified: bool,
    ) -> User:
        """The just-in-time path: create if absent, never clobber if present.

        Distinct from ``upsert_from_clerk`` in exactly one way, and it is the
        important one. The webhook is authoritative for profile data; a session
        token may legitimately carry a narrower claim set. If this path used the
        same ``DO UPDATE set_={...}`` it would overwrite a good email with an
        empty one on every single request -- making the projection worse the more
        the user uses the product.

        ``DO UPDATE`` on ``clerk_synced_at`` alone rather than ``DO NOTHING``,
        because ``DO NOTHING`` returns no row and would force a second SELECT for
        the common case of an existing user.
        """
        now = utc_now()
        statement = (
            pg_insert(User)
            .values(
                id=new_id(),
                clerk_user_id=clerk_user_id,
                email=email or "",
                name=name,
                image_url=image_url,
                email_verified=email_verified,
                clerk_synced_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[User.clerk_user_id],
                set_={"clerk_synced_at": now},
            )
            .returning(User)
        )
        result = await self._session.execute(statement)
        return result.scalar_one()

    async def mark_deactivated(self, clerk_user_id: str) -> User | None:
        """Clerk ``user.deleted``. The row is retained; audit logs reference it."""
        user = await self.get_by_clerk_id(clerk_user_id)
        if user is None:
            return None
        user.deactivated_at = utc_now()
        user.clerk_synced_at = utc_now()
        return user

    async def touch_last_seen(self, user: User) -> None:
        user.last_seen_at = utc_now()


class SyncUserRepository:
    """The subset workers need (ARCHITECTURE 3.3).

    Only the Clerk webhook consumer runs against the sync engine in Phase 1, and
    it needs exactly these three operations. Mirroring the whole async repository
    here would be duplication for its own sake.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_clerk_id(self, clerk_user_id: str) -> User | None:
        return self._session.execute(
            select(User).where(User.clerk_user_id == clerk_user_id)
        ).scalar_one_or_none()

    def upsert_from_clerk(
        self,
        *,
        clerk_user_id: str,
        email: str,
        name: str,
        image_url: str | None,
        email_verified: bool,
    ) -> User:
        now = utc_now()
        statement = (
            pg_insert(User)
            .values(
                id=new_id(),
                clerk_user_id=clerk_user_id,
                email=email,
                name=name,
                image_url=image_url,
                email_verified=email_verified,
                clerk_synced_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[User.clerk_user_id],
                set_={
                    "email": email,
                    "name": name,
                    "image_url": image_url,
                    "email_verified": email_verified,
                    "clerk_synced_at": now,
                    "updated_at": now,
                },
            )
            .returning(User)
        )
        return self._session.execute(statement).scalar_one()

    def mark_deactivated(self, clerk_user_id: str) -> User | None:
        user = self.get_by_clerk_id(clerk_user_id)
        if user is None:
            return None
        user.deactivated_at = utc_now()
        user.clerk_synced_at = utc_now()
        return user
