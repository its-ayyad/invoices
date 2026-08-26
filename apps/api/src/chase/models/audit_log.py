"""``audit_logs`` -- append-only, and wired in from the first commit.

Retrofitting audit coverage costs far more than starting with it, which is why
this table exists in Phase 1 alongside a coverage test that enumerates every
mutating route and fails on any that does not write a row.

"Append-only" is enforced by the *database*, not by convention: the application
role is granted ``INSERT`` and ``SELECT`` on this table and nothing else, so an
``UPDATE`` or ``DELETE`` raises ``InsufficientPrivilege`` even if some future
code path asks for one. See the grants in the Phase 1 migration.

``organization_id`` is nullable here and only here among the org-owned tables:
some audited events genuinely precede an organization existing (a user's first
authenticated request, a failed webhook signature). A NOT NULL column would
force those to be dropped, and the events worth auditing most are often the ones
that happen before the happy path starts.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from chase.db.base import Base, UUIDPrimaryKeyMixin
from chase.models.enums import ActorType, pg_enum


class AuditLog(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "audit_logs"
    __table_args__ = (
        Index(
            "ix_audit_logs_organization_created_desc",
            "organization_id",
            text("created_at DESC"),
        ),
        Index(
            "ix_audit_logs_organization_entity",
            "organization_id",
            "entity_type",
            "entity_id",
        ),
    )

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
    )

    #: Null for SYSTEM and WEBHOOK actors. Deliberately ``ON DELETE SET NULL``
    #: rather than CASCADE: deleting a user must never erase the record of what
    #: they did.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    actor_type: Mapped[ActorType] = mapped_column(
        pg_enum(ActorType, "actor_type"), nullable=False, default=ActorType.USER
    )

    #: Dotted, past tense, stable: ``organization.created``, ``membership.role_changed``.
    action: Mapped[str] = mapped_column(String(120), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True), nullable=True)

    #: Attribute is ``meta`` because ``metadata`` is reserved by SQLAlchemy's
    #: declarative base; the column keeps the name the data model specifies.
    meta: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )

    #: Ties a row to the full internal log for the same request.
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ip: Mapped[str | None] = mapped_column(INET, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
