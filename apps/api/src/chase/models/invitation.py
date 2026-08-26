"""``invitations`` -- hashed, single-use, short-lived, and email-bound.

An invite link is a bearer credential that grants entry to an organization
holding another company's receivables, so it is not sufficient authorization on
its own. Acceptance additionally requires an authenticated Clerk session whose
**verified** email matches the invited address (DATA_MODEL 4.1). A forwarded
link is therefore inert in a stranger's hands.

The column is ``token_hash``, never ``token``. The plaintext exists once, on its
way into an email, and is never written to the database or to a log line -- a
Phase 1 exit criterion asserts both.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import CITEXT
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from chase.core.clock import utc_now
from chase.db.base import Base, OrganizationScopedMixin, UUIDPrimaryKeyMixin
from chase.models.enums import MemberRole, pg_enum

if TYPE_CHECKING:
    from chase.models.organization import Organization


class Invitation(Base, UUIDPrimaryKeyMixin, OrganizationScopedMixin):
    __tablename__ = "invitations"
    __table_args__ = (
        # One *live* invitation per address per org. Partial, so that re-inviting
        # someone who declined -- or who accepted and later left -- is allowed,
        # while double-inviting a pending address is a 409 rather than two
        # links, one of which silently stops working when the other is used.
        Index(
            "uq_invitations_organization_email_pending",
            "organization_id",
            "email",
            unique=True,
            postgresql_where=text("accepted_at IS NULL"),
        ),
        Index("ix_invitations_organization_created", "organization_id", "created_at"),
    )

    email: Mapped[str] = mapped_column(CITEXT, nullable=False)
    role: Mapped[MemberRole] = mapped_column(pg_enum(MemberRole, "member_role"), nullable=False)

    #: SHA-256 of a 256-bit token. Unique because acceptance looks the row up by
    #: this value -- an index that also enforces "no two invitations share a
    #: token" for free.
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    invited_by: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    #: Non-null is what makes the token single-use: acceptance sets it in the
    #: same transaction that creates the membership.
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_by: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    organization: Mapped[Organization] = relationship(back_populates="invitations")

    @property
    def is_pending(self) -> bool:
        return self.accepted_at is None and self.expires_at > utc_now()

    @property
    def is_expired(self) -> bool:
        return self.accepted_at is None and self.expires_at <= utc_now()
