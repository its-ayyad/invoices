"""``memberships`` -- the entire authorization system, and the entire V1 org model.

Three unique constraints do almost all the work here. Each is worth reading as a
rule rather than as schema:

* ``U (user_id, organization_id)`` -- no duplicate memberships.
* ``U (user_id)`` -- **one organization per user.** This plain unique constraint
  is the whole of the V1 decision. Dropping it is the entire schema change needed
  to enable multi-org, which is why the decision is cheap to revisit later
  (DATA_MODEL 4.1, plan D7).
* ``U (organization_id) WHERE role = 'OWNER'`` -- exactly one owner per org, so
  "cannot demote the last owner" is enforced by the database and not only by the
  service that remembers to check.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from chase.db.base import Base, OrganizationScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin
from chase.models.enums import MemberRole, pg_enum

if TYPE_CHECKING:
    from chase.models.organization import Organization
    from chase.models.user import User


class Membership(Base, UUIDPrimaryKeyMixin, OrganizationScopedMixin, TimestampMixin):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("user_id", "organization_id", name="uq_memberships_user_organization"),
        UniqueConstraint("user_id", name="uq_memberships_user_single_org"),
        Index(
            "uq_memberships_single_owner",
            "organization_id",
            unique=True,
            postgresql_where=text("role = 'OWNER'"),
        ),
        Index("ix_memberships_organization_role", "organization_id", "role"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[MemberRole] = mapped_column(pg_enum(MemberRole, "member_role"), nullable=False)

    #: Null for the founding OWNER, who invited nobody to get here.
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    user: Mapped[User] = relationship(back_populates="memberships", foreign_keys=[user_id])
    organization: Mapped[Organization] = relationship(back_populates="memberships")
