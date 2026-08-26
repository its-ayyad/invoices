"""``users`` -- a projection of the Clerk user, not a credential store.

There is no ``password_hash`` column, and there are no ``sessions``,
``email_verification_tokens``, or ``password_reset_tokens`` tables anywhere in
this schema. Clerk owns all of it (DATA_MODEL 4.1).

Every domain row references ``users.id``, **never** ``clerk_user_id``. That one
indirection is what keeps the identity provider swappable and keeps foreign keys
valid if Clerk's state and ours ever diverge.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, String, func
from sqlalchemy.dialects.postgresql import CITEXT
from sqlalchemy.orm import Mapped, mapped_column, relationship

from chase.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from chase.models.membership import Membership


class User(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "users"

    #: The join key to the identity provider. Unique, and the ON CONFLICT target
    #: that makes both write paths -- webhook and just-in-time upsert -- converge
    #: on one row.
    clerk_user_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)

    #: CITEXT because invitation matching compares a Clerk-verified address to an
    #: address a human typed into an invite form. Case-sensitive equality there
    #: would reject a legitimate invitee for capitalising their own email.
    email: Mapped[str] = mapped_column(CITEXT, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    image_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)

    #: Mirrored from Clerk's primary-address state. Invitation acceptance
    #: requires it: an unverified address is an unproven claim, and accepting an
    #: invite on one would let anyone who can type a colleague's address into a
    #: signup form walk into that colleague's organization.
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    #: Makes projection staleness visible rather than invisible.
    clerk_synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    #: Set on Clerk ``user.deleted``. The row is retained, not deleted, because
    #: audit logs reference it -- and an audit trail with dangling actor ids is
    #: not an audit trail.
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    memberships: Mapped[list[Membership]] = relationship(
        back_populates="user",
        foreign_keys="Membership.user_id",
        cascade="all, delete-orphan",
    )

    @property
    def is_active(self) -> bool:
        return self.deactivated_at is None
