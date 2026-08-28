"""Sync tasks: per-connection locking, token refresh, and the retry boundary.

Runs on the **sync** engine. Async SQLAlchemy inside a Celery prefork worker
corrupts the event loop, and we do not do it (ARCHITECTURE §3.3).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import redis as sync_redis
from sqlalchemy import select

from chase.config import get_settings
from chase.core.clock import utc_now
from chase.core.crypto import decrypt_token, encrypt_token, token_aad
from chase.core.logging import get_logger
from chase.db.session import sync_session_scope
from chase.models.enums import AccountingProviderName, ConnectionStatus, SyncScope, SyncStatus
from chase.providers.accounting.base import ConnCtx, ProviderAuthError
from chase.providers.accounting.registry import get_accounting_provider
from chase.repositories.accounting_connections import SyncAccountingConnectionRepository
from chase.repositories.audit_logs import SyncAuditLogRepository
from chase.repositories.sync_jobs import SyncSyncJobRepository
from chase.services.audit import SyncAuditService
from chase.services.sync import SyncOutcome, SyncService
from chase.workers.celery_app import celery_app

log = get_logger(__name__)

#: TTL must exceed the worst-case job duration, or a slow sync loses its lock
#: mid-run and a second worker starts interleaving upserts on the same
#: connection. Longer than `task_time_limit` (300s) on purpose.
LOCK_TTL_SECONDS = 900

LOCK_PREFIX = "sync:connection:"


def _redis_client() -> Any:
    return sync_redis.Redis.from_url(get_settings().redis_url, decode_responses=True)


def _refresh_if_needed(session: Any, connection: Any, provider: Any, settings: Any) -> str:
    """Return a usable access token, refreshing first if it is close to expiry.

    Callers hold the per-connection lock, which is what makes this safe. With a
    **rotating** refresh token, two concurrent refreshes invalidate each other
    and permanently kill the connection -- the lock is mandatory, not an
    optimisation.

    Both tokens are persisted together. Storing the access token without the new
    refresh token would leave the connection holding a credential Intuit has
    already retired.
    """
    key = settings.encryption_key_bytes()
    aad = token_aad(connection.organization_id, connection.provider.value, connection.id)

    skew = timedelta(minutes=5)
    if connection.access_token_expires_at - skew > utc_now():
        return str(decrypt_token(connection.access_token_ciphertext, key, aad))

    import asyncio

    refresh_token = decrypt_token(connection.refresh_token_ciphertext, key, aad)
    tokens = asyncio.run(provider.refresh_tokens(refresh_token))

    connection.access_token_ciphertext = encrypt_token(tokens.access_token, key, aad)
    connection.refresh_token_ciphertext = encrypt_token(tokens.refresh_token, key, aad)
    connection.access_token_expires_at = tokens.access_token_expires_at
    connection.refresh_token_expires_at = tokens.refresh_token_expires_at
    session.commit()

    log.info("sync.token_refreshed", connection_id=str(connection.id))
    return str(tokens.access_token)


def _abandon(session: Any, job: Any, status: SyncStatus, message: str) -> None:
    """Close out a job this run will not execute.

    **Every exit path has to land the job in a terminal state.** The client polls
    the id the API handed it, and ``useSyncJob`` keeps polling while the status
    is QUEUED or RUNNING -- so a worker that returns early without touching the
    row leaves the browser spinning on it forever. Leaving it QUEUED is the same
    bug as never having loaded it.
    """
    if job is None:
        return
    job.status = status
    job.error = message[:2000]
    job.finished_at = utc_now()
    session.commit()


def _close_unowned_job(
    organization_id: uuid.UUID, job_id: uuid.UUID, status: SyncStatus, message: str
) -> None:
    """Terminate a job from outside the main session scope.

    Needed for the lock-contention path, which returns before the sync session
    is ever opened -- and still must not strand the row the browser is polling.
    """
    with sync_session_scope(organization_id) as session:
        job = SyncSyncJobRepository(session).get(organization_id, job_id)
        _abandon(session, job, status, message)


@celery_app.task(name="chase.workers.sync_tasks.run_accounting_sync", bind=True)
def run_accounting_sync(
    self: Any,
    organization_id: str,
    connection_id: str,
    job_id: str | None = None,
    forced_full: bool = False,
) -> str:
    """Import a ledger.

    ``job_id`` names the ``sync_jobs`` row this run must execute -- the row the
    API already created and returned to the browser. **The worker loads it; it
    does not create its own.** Two rows per sync means the client polls one while
    the other does the work, and the polled one never leaves QUEUED.

    It stays optional because system-initiated syncs (a webhook notification, a
    scheduled sweep) have no caller holding an id; those, and only those, get a
    job created here.

    Guarded by a per-connection Redis lock: two concurrent syncs on one
    connection would interleave upserts and race the token refresh. A worker that
    cannot take the lock returns immediately rather than queueing -- the run that
    holds it is already doing this work.
    """
    settings = get_settings()
    org_uuid = uuid.UUID(organization_id)
    conn_uuid = uuid.UUID(connection_id)
    job_uuid = uuid.UUID(job_id) if job_id else None

    redis = _redis_client()
    lock_key = f"{LOCK_PREFIX}{connection_id}"
    # SET NX EX: acquisition and expiry in one atomic command. A separate
    # EXPIRE could leave a permanent lock if the worker died between them.
    if not redis.set(lock_key, "1", nx=True, ex=LOCK_TTL_SECONDS):
        log.info("sync.skipped_locked", connection_id=connection_id)
        if job_uuid is not None:
            # PARTIAL, not FAILED: nothing broke, and the run holding the lock is
            # already fetching exactly what this one would have. It is terminal,
            # which is what stops the client polling a job that will never run.
            _close_unowned_job(
                org_uuid,
                job_uuid,
                SyncStatus.PARTIAL,
                "A sync was already running for this connection, so this one was skipped.",
            )
        return "locked"

    try:
        # Scoped to the organization: without the GUC, RLS returns nothing and
        # the worker reports "no work to do" while silently importing nothing.
        with sync_session_scope(org_uuid) as session:
            connections = SyncAccountingConnectionRepository(session)
            connection = connections.get(org_uuid, conn_uuid)

            job = (
                SyncSyncJobRepository(session).get(org_uuid, job_uuid)
                if job_uuid is not None
                else None
            )
            if job_uuid is not None and job is None:
                # The row was deleted, or belongs to another tenant. Refusing is
                # the only safe answer -- inventing a replacement would resurrect
                # the very second-row bug this parameter exists to remove.
                log.error("sync.job_missing", job_id=job_id, connection_id=connection_id)
                return "missing_job"
            if job is not None and job.is_terminal:
                # A redelivered Celery message for work already finished.
                log.info("sync.job_already_terminal", job_id=job_id, status=job.status.value)
                return str(job.status.value)

            if connection is None:
                log.error("sync.connection_missing", connection_id=connection_id)
                _abandon(session, job, SyncStatus.FAILED, "That connection no longer exists.")
                return "missing"
            if connection.status is ConnectionStatus.DISCONNECTED:
                _abandon(
                    session,
                    job,
                    SyncStatus.FAILED,
                    "QuickBooks is disconnected. Reconnect to sync again.",
                )
                return "disconnected"

            provider = get_accounting_provider(connection.provider, settings)
            audit = SyncAuditService(SyncAuditLogRepository(session))
            service = SyncService(
                session=session, provider=provider, audit=audit, settings=settings
            )

            try:
                access_token = _refresh_if_needed(session, connection, provider, settings)
            except ProviderAuthError:
                connection.status = ConnectionStatus.EXPIRED
                connection.last_error = "QuickBooks authorization expired. Please reconnect."
                session.commit()
                log.warning("sync.refresh_failed", connection_id=connection_id)
                _abandon(
                    session,
                    job,
                    SyncStatus.FAILED,
                    "QuickBooks authorization expired. Please reconnect.",
                )
                return "expired"

            ctx = ConnCtx(
                organization_id=connection.organization_id,
                connection_id=connection.id,
                external_company_id=connection.external_company_id,
                access_token=access_token,
            )

            if job is None:
                job = service.start_job(connection, scope=SyncScope.FULL, forced_full=forced_full)
            outcome: SyncOutcome = service.run(job, connection, ctx)
            service.finish_job(job, outcome)
            _enqueue_metrics_recompute(session, connection.organization_id, job)
            return str(outcome.status.value)
    finally:
        # Release only our own lock. A blind DELETE could drop a lock a *later*
        # run acquired after ours expired.
        try:
            redis.delete(lock_key)
        finally:
            redis.close()


def _enqueue_metrics_recompute(session: Any, organization_id: uuid.UUID, job: Any) -> None:
    """Refresh the behavioural cache for customers this run actually touched.

    Scoped to what moved rather than the whole ledger: the recompute should
    cost what the sync cost, not what the organization is worth.

    Best-effort. A sync that imported correctly has done its job; failing it
    because a derived cache could not be refreshed would turn a cosmetic
    staleness into a lost import, and `metrics_computed_at` already makes the
    staleness visible.
    """
    from chase.repositories.metrics import MetricsRepository
    from chase.workers.metrics_tasks import recompute_customer_metrics

    if job.started_at is None:
        return
    try:
        touched = MetricsRepository(session).customer_ids_with_activity(
            organization_id, since=job.started_at
        )
        if not touched:
            return
        recompute_customer_metrics.delay(
            organization_id=str(organization_id),
            customer_ids=[str(value) for value in touched],
        )
    except Exception as exc:  # a stale cache must not fail a good import
        log.warning("metrics.enqueue_failed", error=type(exc).__name__)


def _organization_ids() -> list[uuid.UUID]:
    """Every organization id, for system jobs that legitimately span tenants.

    **Why this exists.** A sweep that opens ``sync_session_scope()`` with no
    organization leaves the RLS GUC unset, and every org-owned query then
    returns nothing -- silently, as "no work to do". `organizations` is not an
    org-owned table and carries no RLS policy, so enumerating it is permitted;
    each tenant's actual work then happens inside a properly scoped session.

    This keeps least privilege intact. The alternative -- running sweeps as the
    owner role, which has BYPASSRLS -- would hand every background task the
    ability to read across tenants, to fix a problem that is really just "the
    job forgot to say which tenant it is acting for".

    Returns ids only. No tenant data crosses this boundary.
    """
    with sync_session_scope() as session:
        from chase.models.organization import Organization

        return list(
            session.execute(select(Organization.id).where(Organization.deleted_at.is_(None)))
            .scalars()
            .all()
        )


@celery_app.task(name="chase.workers.sync_tasks.refresh_expiring_tokens", bind=True)
def refresh_expiring_tokens(self: Any) -> int:
    """Keep-alive sweep for rotating refresh tokens (QB5).

    QuickBooks refresh tokens rotate on a ~24-26 hour cadence, so a connection
    that is simply idle between syncs can die on its own. Refresh-on-demand alone
    would discover that only when a user next asked for a sync -- by which point
    they must reconnect.

    Runs across every tenant by design: it is a system job with no caller
    organization, and scoping it to one would leave every other connection to
    die silently.
    """
    settings = get_settings()
    horizon = utc_now() + timedelta(hours=settings.quickbooks_token_keepalive_hours)
    refreshed = 0

    # Per organization, not one unscoped pass: RLS hides every connection from a
    # session with no organization GUC, so a single sweep would find nothing and
    # report success.
    for organization_id in _organization_ids():
        with sync_session_scope(organization_id) as session:
            connections = SyncAccountingConnectionRepository(session)
            due = connections.due_for_keepalive(horizon)

            for connection in due:
                provider = get_accounting_provider(connection.provider, settings)
                try:
                    _refresh_if_needed(session, connection, provider, settings)
                    refreshed += 1
                except ProviderAuthError:
                    connection.status = ConnectionStatus.EXPIRED
                    connection.last_error = "QuickBooks authorization expired. Please reconnect."
                    session.commit()
                    log.warning("sync.keepalive_expired", connection_id=str(connection.id))
                except Exception as exc:  # one bad connection must not stop the sweep
                    log.warning(
                        "sync.keepalive_error",
                        connection_id=str(connection.id),
                        error=type(exc).__name__,
                    )

    log.info("sync.keepalive_swept", refreshed=refreshed)
    return refreshed


@celery_app.task(name="chase.workers.sync_tasks.reconcile_connections", bind=True)
def reconcile_connections(self: Any) -> int:
    """Periodic incremental sync -- the safety net beneath webhooks.

    Webhooks are the fast path and this is the correctness floor. Intuit's
    notifications are aggregated and best-effort: a delivery can be dropped, our
    endpoint can be briefly unreachable, and an unverifiable signature is
    answered 401 by design. Any of those silently staled the ledger until
    somebody clicked Sync -- which is the manual step this product exists to
    remove.

    Incremental, never forced-full: this runs on a timer against every
    connected tenant, and a full re-import on each pass would burn the
    provider's rate limit to re-read data that has not changed. `SyncService`
    still escalates to a full pass on its own if a connection has been idle
    beyond the CDC window.

    Enqueues rather than syncing inline, so one slow tenant cannot delay the
    rest, and the per-connection Redis lock still serialises against a manual
    sync or a webhook that fires at the same moment.
    """
    settings = get_settings()
    horizon = utc_now() - timedelta(minutes=settings.quickbooks_sync_interval_minutes)
    enqueued = 0

    for organization_id in _organization_ids():
        with sync_session_scope(organization_id) as session:
            due = SyncAccountingConnectionRepository(session).due_for_reconciliation(horizon)
            for connection in due:
                run_accounting_sync.delay(
                    organization_id=str(connection.organization_id),
                    connection_id=str(connection.id),
                    forced_full=False,
                )
                enqueued += 1

    log.info("sync.reconciliation_swept", connections=enqueued)
    return enqueued


@celery_app.task(name="chase.workers.sync_tasks.process_quickbooks_event", bind=True)
def process_quickbooks_event(self: Any, realm_id: str, webhook_event_ids: list[str]) -> str:
    """Act on verified webhook events for ONE QuickBooks company.

    The handler already verified the signature and recorded the rows; this task
    never re-checks a signature and never trusts an unverified payload, because
    it only reads rows the handler wrote.

    **It also never trusts the payload's values.** The notification says *which*
    entity changed, not what it changed to, so the response is to run a sync --
    an authenticated read from QuickBooks. That is invariant I1: the provider is
    the only source of truth for money. A worker that wrote financial data from a
    webhook body would hand anyone with a leaked verifier token the ability to
    rewrite a customer's ledger.
    """
    from chase.repositories.webhook_events import SyncWebhookEventRepository

    # Realm -> organization resolution happens HERE, not in the handler: it
    # needs a database read, and the handler must answer within 3 seconds.
    #
    # The realm lookup runs per organization. `accounting_connections` is
    # RLS-protected, so an unscoped session sees no rows at all and every
    # notification would be filed "unknown realm" -- the automatic update path
    # failing silently rather than loudly. At most one organization can match:
    # a partial unique index binds a connected realm to exactly one tenant.
    resolved: tuple[uuid.UUID, uuid.UUID] | None = None
    for candidate_org in _organization_ids():
        with sync_session_scope(candidate_org) as session:
            found = SyncAccountingConnectionRepository(session).resolve_by_realm(
                AccountingProviderName.QUICKBOOKS, realm_id
            )
            if found is not None:
                resolved = (found.organization_id, found.id)
                break

    with sync_session_scope() as session:
        # `webhook_events` carries no RLS policy -- receipt precedes
        # organization resolution, which is why it is exempt (see the
        # org-scope lint rule's NOT_TENANT_SCOPED entry).
        events = SyncWebhookEventRepository(session)

        if resolved is None:
            # A realm we do not know, or one that has been disconnected. Recorded
            # IGNORED and answered 200 upstream -- an error would make Intuit
            # retry a notification we will never want.
            for event_id in webhook_event_ids:
                event = events.get(uuid.UUID(event_id))
                if event is not None:
                    events.mark_ignored(event, f"no connected realm {realm_id}")
            session.commit()
            log.info("quickbooks_event.unknown_realm", realm_id=realm_id)
            return "ignored"

        organization_id, connection_id = resolved

        for event_id in webhook_event_ids:
            event = events.get(uuid.UUID(event_id))
            if event is not None:
                event.organization_id = organization_id
                events.mark_processed(event)
        session.commit()

    # Re-fetch authoritative data. Reuses the ordinary sync path -- incremental,
    # locked, checkpointed -- rather than a second, subtly different code path
    # that would need its own correctness proof.
    run_accounting_sync(
        organization_id=str(organization_id),
        connection_id=str(connection_id),
        forced_full=False,
    )

    log.info(
        "quickbooks_event.processed",
        realm_id=realm_id,
        events=len(webhook_event_ids),
        organization_id=str(organization_id),
    )
    return "processed"


__all__ = [
    "AccountingProviderName",
    "SyncStatus",
    "process_quickbooks_event",
    "reconcile_connections",
    "refresh_expiring_tokens",
    "run_accounting_sync",
]
