"""``/api/v1/integrations`` -- connect, status, disconnect.

The callback is the one endpoint in this API that is reached by a **browser
redirect from a third party** rather than by our own client. That shapes two
things:

* It cannot require a bearer token, because a redirect carries no
  ``Authorization`` header. Its authentication is the Redis-bound single-use
  ``state``, which is why that binding is the whole CSRF defence.
* It answers with a 302 to the web app, not with JSON. A user who just clicked
  "Authorize" at Intuit should land on a page, not on a payload.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.responses import RedirectResponse

from chase.api.v1.deps import (
    RateLimiterDep,
    RedisDep,
    RequireAdmin,
    RequireMember,
    SessionDep,
    SettingsDep,
    enforce_api_rate_limit,
    get_integration_service,
)
from chase.core.context import ActorContext
from chase.core.errors import BadRequestError, NotFoundError
from chase.core.logging import get_logger
from chase.core.ratelimit import Limit
from chase.models.enums import AccountingProviderName
from chase.repositories.accounting_connections import AccountingConnectionRepository
from chase.repositories.ledger import LedgerCounts, LedgerRepository
from chase.repositories.sync_jobs import SyncJobRepository
from chase.schemas.base import ErrorResponse
from chase.schemas.integration import (
    AccountingConnectionResponse,
    ConnectResponse,
    IntegrationsStatusResponse,
    SyncCountsResponse,
    SyncJobListResponse,
    SyncJobResponse,
    TriggerSyncRequest,
)
from chase.services.integration import IntegrationService
from chase.workers.sync_tasks import run_accounting_sync

log = get_logger(__name__)

router = APIRouter(prefix="/integrations", tags=["integrations"])

PROVIDER = AccountingProviderName.QUICKBOOKS


async def _connection_response(
    session: SessionDep, actor: ActorContext
) -> AccountingConnectionResponse | None:
    connections = AccountingConnectionRepository(session)
    connection = await connections.get_live(actor.require_organization_id, PROVIDER)
    if connection is None:
        return None

    counts: LedgerCounts = await LedgerRepository(session).counts(actor.require_organization_id)
    # The import the browser may not have started: after OAuth the user is
    # redirected back from Intuit with no job id, so this is how the screen
    # learns a first sync is running and when it finishes.
    active = await SyncJobRepository(session).active_for_organization(actor.require_organization_id)
    return AccountingConnectionResponse(
        id=connection.id,
        provider=connection.provider,
        status=connection.status,
        company_name=connection.company_name,
        connected_at=connection.connected_at,
        last_synced_at=connection.last_synced_at,
        last_error=connection.last_error,
        counts=SyncCountsResponse(
            customers=counts.customers, invoices=counts.invoices, payments=counts.payments
        ),
        active_sync_job=(SyncJobResponse.model_validate(active) if active is not None else None),
    )


@router.get(
    "",
    response_model=IntegrationsStatusResponse,
    responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="Connection status for accounting and email",
)
async def get_integrations(
    actor: RequireMember,
    session: SessionDep,
    _: None = Depends(enforce_api_rate_limit),
) -> IntegrationsStatusResponse:
    return IntegrationsStatusResponse(accounting=await _connection_response(session, actor))


@router.post(
    "/accounting/quickbooks/connect",
    response_model=ConnectResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse, "description": "Already connected"},
        429: {"model": ErrorResponse},
    },
    summary="Begin QuickBooks authorization [ADMIN]",
)
async def connect_quickbooks(
    actor: RequireAdmin,
    session: SessionDep,
    limiter: RateLimiterDep,
    settings: SettingsDep,
    service: IntegrationService = Depends(get_integration_service),
) -> ConnectResponse:
    # Same budget as sync: minting authorization URLs is cheap for us and
    # generates outbound consent traffic, so it is not left unbounded.
    await limiter.enforce(
        f"integration-connect:org:{actor.require_organization_id}",
        Limit.per_hour(settings.rate_limit_sync_per_hour),
    )
    pending = await service.begin_authorization(actor, PROVIDER)
    await session.commit()
    return ConnectResponse(authorization_url=pending.authorization_url)


@router.get(
    "/accounting/quickbooks/callback",
    include_in_schema=False,
    summary="QuickBooks OAuth redirect target (authenticated by bound state)",
)
async def quickbooks_callback(
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    service: IntegrationService = Depends(get_integration_service),
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    realm_id: str | None = Query(default=None, alias="realmId"),
    error: str | None = Query(default=None),
) -> Response:
    """Complete the OAuth exchange and bind the realm.

    Every failure path redirects to ``/settings/integrations`` with a status
    query parameter rather than rendering an error: the user is in a browser
    mid-flow, and a JSON error body would be a dead end.
    """
    settings_url = f"{settings.app_url.rstrip('/')}/settings/integrations"

    # The user declined at Intuit, or Intuit refused. Not our error.
    if error is not None:
        log.info("integration.callback_declined", provider_error=error)
        return RedirectResponse(f"{settings_url}?status=declined", status_code=302)

    if not (code and state and realm_id):
        log.warning("integration.callback_missing_params")
        return RedirectResponse(f"{settings_url}?status=invalid", status_code=302)

    try:
        # Consuming the state IS the authentication for this request. It is
        # atomic and single-use, so a replayed callback cannot succeed.
        oauth_state = await service.consume_state(state)
    except BadRequestError:
        return RedirectResponse(f"{settings_url}?status=expired", status_code=302)

    # The actor is reconstructed from the STATE, never from the query string --
    # the whole point of the binding. `request_id` comes from middleware.
    actor = ActorContext(
        user_id=oauth_state.user_id,
        organization_id=oauth_state.organization_id,
        role=None,
        request_id="",
    )

    from chase.db.session import set_organization_scope_async, set_user_scope_async

    await set_user_scope_async(session, oauth_state.user_id)
    await set_organization_scope_async(session, oauth_state.organization_id)

    try:
        connection = await service.complete_authorization(
            actor, provider=PROVIDER, code=code, realm_id=realm_id
        )

        # The first import starts here, not on the user's next click. The screen
        # they are about to land on says "Your first import has started", and a
        # freshly connected ledger showing zero invoices is indistinguishable
        # from a broken integration.
        #
        # Enqueued at most once. `state` is single-use (GETDEL), so a replayed
        # callback never reaches this line; this check covers the rest -- a
        # retried request, or a reconnect while an import is already running.
        # The worker's per-connection Redis lock is the final backstop, and no
        # path here can duplicate ledger rows regardless, because every write is
        # an idempotent upsert on a natural key.
        jobs = SyncJobRepository(session)
        active = await jobs.active_for_connection(
            oauth_state.organization_id, connection_id=connection.id
        )
        initial = (
            None
            if active is not None
            else await jobs.create_queued(
                oauth_state.organization_id,
                connection_id=connection.id,
                provider=PROVIDER,
                forced_full=connection.last_synced_at is None,
            )
        )
        # Read before the commit: the enqueue below must not touch the ORM.
        initial_job_id = str(initial.id) if initial is not None else None
        initial_full = initial.forced_full if initial is not None else False
        connection_id = str(connection.id)

        await session.commit()
    except Exception as exc:  # always land the user on a page
        await session.rollback()
        # A realm already bound to another organization surfaces here as an
        # IntegrityError on the partial unique index. That is the cross-tenant
        # guard doing its job, and the user needs a comprehensible answer.
        name = type(exc).__name__
        log.warning("integration.callback_failed", error_type=name)
        outcome = "already_connected" if "Integrity" in name else "failed"
        return RedirectResponse(f"{settings_url}?status={outcome}", status_code=302)

    # After the commit, so the worker cannot race the rows into existence.
    if initial_job_id is not None:
        run_accounting_sync.delay(
            organization_id=str(oauth_state.organization_id),
            connection_id=connection_id,
            job_id=initial_job_id,
            forced_full=initial_full,
        )
        log.info(
            "integration.initial_sync_enqueued",
            organization_id=str(oauth_state.organization_id),
        )

    return RedirectResponse(f"{settings_url}?status=connected", status_code=302)


@router.post(
    "/accounting/disconnect",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
    summary="Disconnect the accounting provider [ADMIN]",
)
async def disconnect_accounting(
    actor: RequireAdmin,
    session: SessionDep,
    service: IntegrationService = Depends(get_integration_service),
    _: None = Depends(enforce_api_rate_limit),
) -> Response:
    await service.disconnect(actor, PROVIDER)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


@router.post(
    "/accounting/sync",
    response_model=SyncJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
    summary="Trigger a synchronization [ADMIN]",
)
async def trigger_sync(
    payload: TriggerSyncRequest,
    actor: RequireAdmin,
    session: SessionDep,
    limiter: RateLimiterDep,
    settings: SettingsDep,
) -> SyncJobResponse:
    """Enqueue a sync and return its job id.

    **Sync is always a job, never a request** (ARCHITECTURE 7). A full ledger
    import takes minutes; an HTTP request that waited for one would be a timeout
    with extra steps. The client polls `sync/{job_id}`.
    """
    organization_id = actor.require_organization_id
    await limiter.enforce(
        f"sync:org:{organization_id}", Limit.per_hour(settings.rate_limit_sync_per_hour)
    )

    connections = AccountingConnectionRepository(session)
    connection = await connections.get_live(organization_id, PROVIDER)
    if connection is None:
        raise NotFoundError("Connect QuickBooks before syncing.")

    jobs = SyncJobRepository(session)
    job = await jobs.create_queued(
        organization_id, connection_id=connection.id, provider=PROVIDER, forced_full=payload.full
    )
    await session.commit()

    # Enqueued after the commit so the worker cannot beat the row into
    # existence and find nothing.
    #
    # `job_id` is what makes the returned id worth polling: the worker executes
    # THIS row. Without it the worker writes a second job, does the work there,
    # and the client watches the one it was given sit at QUEUED forever.
    run_accounting_sync.delay(
        organization_id=str(organization_id),
        connection_id=str(connection.id),
        job_id=str(job.id),
        forced_full=payload.full,
    )
    return SyncJobResponse.model_validate(job)


# NOTE: `/sync/history` is declared BEFORE `/sync/{job_id}`. FastAPI matches
# routes in registration order, so the parameterised route would otherwise
# swallow "history" and reject it as a malformed UUID.
@router.get(
    "/accounting/sync/history",
    response_model=SyncJobListResponse,
    responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="Recent synchronization history",
)
async def get_sync_history(
    actor: RequireMember,
    session: SessionDep,
    _: None = Depends(enforce_api_rate_limit),
) -> SyncJobListResponse:
    jobs = await SyncJobRepository(session).list_recent(actor.require_organization_id)
    return SyncJobListResponse(data=[SyncJobResponse.model_validate(j) for j in jobs])


@router.get(
    "/accounting/sync/{job_id}",
    response_model=SyncJobResponse,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    summary="One synchronization job",
)
async def get_sync_job(
    job_id: uuid.UUID,
    actor: RequireMember,
    session: SessionDep,
    _: None = Depends(enforce_api_rate_limit),
) -> SyncJobResponse:
    job = await SyncJobRepository(session).get(actor.require_organization_id, job_id)
    if job is None:
        # 404 rather than 403 for another organization's job: a 403 would
        # confirm the id exists and turn UUIDs into an enumeration oracle.
        raise NotFoundError("That sync job could not be found.")
    return SyncJobResponse.model_validate(job)
