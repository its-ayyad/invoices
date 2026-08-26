"""``/health`` and ``/ready`` -- and why they are not the same endpoint.

Confusing these is a classic and expensive mistake (ARCHITECTURE 9):

* ``/health`` is **liveness**. It answers "is this process running?" and performs
  **no dependency checks**. If it checked the database, a brief DB blip would
  make every pod fail its liveness probe, get killed, and restart -- turning a
  recoverable database hiccup into a full outage, and adding a thundering herd of
  reconnecting processes at the worst possible moment.

* ``/ready`` is **readiness**. It checks the database and Redis, and the
  orchestrator uses it to decide whether to *route traffic* here. A failure takes
  the pod out of the load balancer and leaves it running, which is exactly the
  right response to "my dependencies are down".

Both are unauthenticated -- they carry no tenant data, and requiring a token
would make them useless to a probe.
"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response, status
from sqlalchemy import text

from chase.core.logging import get_logger
from chase.db.session import async_session_context
from chase.schemas.identity import HealthResponse, ReadinessComponent, ReadinessResponse

log = get_logger(__name__)

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse, summary="Liveness (no dependency checks)")
async def health() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse}},
    summary="Readiness (database + Redis)",
)
async def ready(request: Request, response: Response) -> ReadinessResponse:
    database = await _check_database()
    redis = await _check_redis(request)

    ok = database.ok and redis.ok
    if not ok:
        # A plain 503 with the component detail, not the error envelope: this is
        # consumed by an orchestrator, not by a client that switches on codes.
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return ReadinessResponse(status="ready" if ok else "not_ready", database=database, redis=redis)


async def _check_database() -> ReadinessComponent:
    try:
        async with async_session_context() as session:
            await session.execute(text("SELECT 1"))
        return ReadinessComponent(ok=True)
    except Exception as exc:
        log.error("ready.database_unavailable", error=str(exc))
        # The exception text is logged, not returned: it can contain the
        # connection string, and /ready is unauthenticated.
        return ReadinessComponent(ok=False, detail="unavailable")


async def _check_redis(request: Request) -> ReadinessComponent:
    try:
        await request.app.state.redis.ping()
        return ReadinessComponent(ok=True)
    except Exception as exc:
        log.error("ready.redis_unavailable", error=str(exc))
        return ReadinessComponent(ok=False, detail="unavailable")
