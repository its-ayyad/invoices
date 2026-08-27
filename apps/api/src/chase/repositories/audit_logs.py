"""``audit_logs`` access -- insert and read, never update or delete.

There is no ``update`` or ``delete`` method in this file, and adding one would
not help: the application role holds only ``INSERT`` and ``SELECT`` on this
table, so PostgreSQL raises ``InsufficientPrivilege`` regardless of what the code
asks for. The absence here is documentation; the grant is the enforcement.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Select, select, tuple_

from chase.core.pagination import Cursor, clamp_limit
from chase.models.audit_log import AuditLog

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session


class AuditLogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, entry: AuditLog) -> AuditLog:
        self._session.add(entry)
        return entry

    async def list_page(
        self,
        organization_id: uuid.UUID,
        *,
        limit: int | None = None,
        cursor: Cursor | None = None,
        entity_type: str | None = None,
        entity_id: uuid.UUID | None = None,
    ) -> tuple[Sequence[AuditLog], bool]:
        """One page, plus whether another exists.

        Fetches ``limit + 1`` rows and reports the overflow rather than running a
        second COUNT query -- the count would be both slower and wrong under
        concurrent inserts.
        """
        effective_limit = clamp_limit(limit)

        statement: Select[tuple[AuditLog]] = select(AuditLog).where(
            AuditLog.organization_id == organization_id
        )
        if entity_type is not None:
            statement = statement.where(AuditLog.entity_type == entity_type)
        if entity_id is not None:
            statement = statement.where(AuditLog.entity_id == entity_id)
        if cursor is not None:
            # Keyset on (created_at, id). The id breaks ties within a millisecond
            # so a page boundary can never repeat or skip a row -- which is the
            # whole reason this is not OFFSET.
            # `sqlalchemy.tuple_` rather than a Python tuple comparison: the
            # latter compares the *column objects* in Python and produces a
            # constant, silently returning the whole table. PostgreSQL evaluates
            # this as a real row-wise comparison, which is also what lets the
            # (created_at, id) index serve it.
            # `cursor.key` is this log's `created_at`, rendered by `cursor_key`.
            # NOT NULL on this table, so there is no null block to handle.
            anchor = datetime.fromisoformat(cursor.key or "")
            statement = statement.where(
                tuple_(AuditLog.created_at, AuditLog.id) < (anchor, cursor.id)
            )

        statement = statement.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(
            effective_limit + 1
        )

        rows = list((await self._session.execute(statement)).scalars().all())
        has_more = len(rows) > effective_limit
        return rows[:effective_limit], has_more


class SyncAuditLogRepository:
    """Workers audit too -- webhook processing writes rows (ARCHITECTURE 3.3)."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, entry: AuditLog) -> AuditLog:
        self._session.add(entry)
        return entry
