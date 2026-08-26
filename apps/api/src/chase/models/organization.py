"""``organizations`` -- the tenancy root.

Every org-owned table in every later phase has a foreign key to this one. There
is no ``{id}`` path parameter anywhere in the API that reaches it: the
organization is always the caller's own, resolved from their membership
(API 1.3), which makes the "wrong org id" authorization check structurally
unnecessary rather than merely reliable.
"""

from __future__ import annotations

from datetime import datetime, time
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, Integer, String, Time
from sqlalchemy.orm import Mapped, mapped_column, relationship

from chase.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from chase.models.enums import ApprovalMode, OrgTone, pg_enum

if TYPE_CHECKING:
    from chase.models.invitation import Invitation
    from chase.models.membership import Membership


class Organization(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "organizations"
    __table_args__ = (
        # Invariant I3, in the database. FEATURE_AUTO_SEND=false in config is the
        # other half; this is the half that cannot be changed by an env var, a
        # deploy, or an UPDATE. The migration that ships auto-send drops it
        # deliberately and visibly.
        CheckConstraint(
            "approval_mode = 'MANUAL'",
            name="approval_mode_manual_in_v1",
        ),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    industry: Mapped[str | None] = mapped_column(String(120), nullable=True)

    #: IANA name. Overdue-ness is evaluated in this timezone, not in UTC and not
    #: in the viewer's -- an invoice is late according to the business that
    #: issued it (DATA_MODEL 4.4).
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="USD")

    default_tone: Mapped[OrgTone] = mapped_column(
        pg_enum(OrgTone, "org_tone"), nullable=False, default=OrgTone.PROFESSIONAL
    )
    approval_mode: Mapped[ApprovalMode] = mapped_column(
        pg_enum(ApprovalMode, "approval_mode"), nullable=False, default=ApprovalMode.MANUAL
    )

    quiet_hours_start: Mapped[time | None] = mapped_column(Time, nullable=True)
    quiet_hours_end: Mapped[time | None] = mapped_column(Time, nullable=True)
    min_days_between_reminders: Mapped[int] = mapped_column(Integer, nullable=False, default=5)

    #: Soft delete. ``DELETE /organizations/current`` schedules deletion after
    #: DELETION_GRACE_PERIOD_DAYS rather than destroying a ledger on one click.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    memberships: Mapped[list[Membership]] = relationship(
        back_populates="organization", cascade="all, delete-orphan"
    )
    invitations: Mapped[list[Invitation]] = relationship(
        back_populates="organization", cascade="all, delete-orphan"
    )
