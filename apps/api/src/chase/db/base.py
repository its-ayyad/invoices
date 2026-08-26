"""Declarative base, naming conventions, and the two mixins every table uses."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import DateTime, ForeignKey, MetaData, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from chase.core.ids import new_id

# Explicit naming so Alembic autogenerate produces stable, reviewable names and
# `alembic check` does not report spurious drift. Without this, unnamed
# constraints get server-assigned names that differ between a fresh create and a
# migration chain -- which shows up as a permanent phantom diff in CI.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    type_annotation_map: ClassVar[dict[Any, Any]] = {
        uuid.UUID: PgUUID(as_uuid=True),
        dict[str, Any]: JSONB,
    }

    def __repr__(self) -> str:
        identifier = getattr(self, "id", None)
        return f"<{type(self).__name__} id={identifier}>"


class UUIDPrimaryKeyMixin:
    """Application-generated UUIDv7 primary key (DATA_MODEL 1)."""

    id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), primary_key=True, default=new_id)


class TimestampMixin:
    """``created_at`` on every table; ``updated_at`` on mutable ones.

    Defaults are ``server_default=now()`` so a row inserted by a migration or by
    psql carries a timestamp too -- a Python-side default would leave those NULL
    and quietly break any ordering that assumes otherwise.
    """

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class OrganizationScopedMixin:
    """The tenancy column, on every org-owned table.

    Denormalized deliberately, including onto tables reachable only through a
    parent (DATA_MODEL 1). Two things depend on it being local:

    * every isolation check becomes a predicate on the row itself rather than a
      join the query author has to remember to write, and
    * row-level security has something to key a policy on, which it could not do
      through a join.
    """

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
