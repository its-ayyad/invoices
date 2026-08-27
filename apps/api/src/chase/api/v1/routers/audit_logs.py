"""``/api/v1/audit-logs`` -- read-only, ADMIN, cursor-paginated."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query

from chase.api.v1.deps import (
    AuditRepositoryDep,
    RequireAdmin,
    SettingsDep,
    enforce_api_rate_limit,
)
from chase.core.pagination import AUDIT_SORT, Cursor, cursor_key, decode_cursor, encode_cursor
from chase.schemas.base import ErrorResponse
from chase.schemas.identity import AuditLogPageResponse, AuditLogResponse

router = APIRouter(prefix="/audit-logs", tags=["audit"])


@router.get(
    "",
    response_model=AuditLogPageResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
    summary="Audit log for the caller's organization [ADMIN]",
)
async def list_audit_logs(
    actor: RequireAdmin,
    repository: AuditRepositoryDep,
    settings: SettingsDep,
    entity_type: str | None = Query(default=None, max_length=64),
    entity_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None),
    _: None = Depends(enforce_api_rate_limit),
) -> AuditLogPageResponse:
    """There is no write endpoint here, and there will not be one.

    Audit rows are written by services, inside the transaction of the change they
    describe. An HTTP route that appended to this log would let a client author
    its own history.
    """
    secret = settings.app_secret.get_secret_value()
    decoded: Cursor | None = (
        decode_cursor(cursor, secret, expected_sort=AUDIT_SORT) if cursor else None
    )

    rows, has_more = await repository.list_page(
        actor.require_organization_id,
        limit=limit,
        cursor=decoded,
        entity_type=entity_type,
        entity_id=entity_id,
    )

    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        next_cursor = encode_cursor(
            Cursor(sort=AUDIT_SORT, key=cursor_key(last.created_at), id=last.id), secret
        )

    return AuditLogPageResponse(
        data=[
            AuditLogResponse(
                id=row.id,
                action=row.action,
                entity_type=row.entity_type,
                entity_id=row.entity_id,
                actor_type=row.actor_type,
                user_id=row.user_id,
                metadata=row.meta,
                request_id=row.request_id,
                created_at=row.created_at,
            )
            for row in rows
        ],
        next_cursor=next_cursor,
    )
