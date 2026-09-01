"""Celery application, beat schedule, and the retry policy every task inherits.

Workers use the **sync** engine (psycopg). Async SQLAlchemy inside Celery prefork
workers corrupts the event loop, and we do not do it (ARCHITECTURE 3.3).
"""

from __future__ import annotations

from typing import Any

from celery import Celery, Task
from celery.schedules import crontab
from celery.signals import setup_logging, task_postrun, task_prerun

from chase.config import get_settings
from chase.core.ids import new_id
from chase.core.logging import (
    bind_request_context,
    clear_request_context,
    configure_logging,
    get_logger,
)

log = get_logger(__name__)
settings = get_settings()

celery_app = Celery(
    "chase",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=[
        "chase.workers.tasks",
        "chase.workers.sync_tasks",
        "chase.workers.metrics_tasks",
        "chase.workers.recommendation_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    # Ack AFTER the task returns, so a worker killed mid-task redelivers instead
    # of silently dropping the job. Requires every task to be idempotent -- which
    # they are, by design: webhook processing keys off `webhook_events`, and the
    # invitation email is safe to send twice.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # Without this, one worker prefetches a batch and sits on it while its idle
    # siblings do nothing.
    worker_prefetch_multiplier=1,
    task_time_limit=300,
    task_soft_time_limit=270,
    result_expires=3600,
    broker_connection_retry_on_startup=True,
)


class BaseTask(Task):
    """Exponential backoff with jitter, for every task.

    Jitter matters more than it looks: a provider outage fails a thousand tasks
    at the same instant, and without jitter all thousand retry at the same
    instant too -- turning our retry policy into a synchronized flood aimed at a
    service that is already struggling.
    """

    autoretry_for = (Exception,)
    max_retries = 5
    retry_backoff = True
    retry_backoff_max = 600
    retry_jitter = True


celery_app.Task = BaseTask

# Beat. The JWKS refresh is what keeps Clerk off the request hot path: the cache
# is renewed in the background well before its TTL, so a normal request never
# waits on a fetch (API 1.2).
celery_app.conf.beat_schedule = {
    # QuickBooks refresh tokens rotate on a ~24-26h cadence, so an idle
    # connection can die between syncs. This sweep is what stops that being
    # discovered by a user (QB5).
    "refresh-expiring-provider-tokens": {
        "task": "chase.workers.sync_tasks.refresh_expiring_tokens",
        "schedule": 3600.0,
    },
    # The safety net beneath webhooks. Runs at the sync interval; each pass
    # only enqueues connections that have actually gone stale, so a healthy
    # webhook-fed tenant costs one indexed query and nothing else.
    "reconcile-accounting-connections": {
        "task": "chase.workers.sync_tasks.reconcile_connections",
        "schedule": max(60.0, settings.quickbooks_sync_interval_minutes * 60.0),
    },
    # Overnight, so a business owner opens the Action Center to decisions made
    # against the previous day's closing ledger rather than to an empty feed.
    # The `fact_hash` gate inside the service means an unchanged ledger costs
    # indexed queries and no tokens.
    "sweep-collection-recommendations": {
        "task": "chase.workers.recommendation_tasks.sweep_all_organizations",
        "schedule": crontab(hour=6, minute=0),
    },
    "refresh-clerk-jwks": {
        "task": "chase.workers.tasks.refresh_clerk_jwks",
        # Half the cache TTL, so a failed refresh has a full second attempt
        # before anything expires.
        "schedule": max(60.0, settings.clerk_jwks_cache_seconds / 2),
    },
}


@setup_logging.connect
def _configure_worker_logging(**_kwargs: Any) -> None:
    """Take over Celery's logging so worker output is the same JSON as the API's."""
    configure_logging(get_settings())


@task_prerun.connect
def _bind_task_context(
    task_id: str | None = None, task: Task | None = None, **_kwargs: Any
) -> None:
    """Give every worker log line a traceable id.

    A webhook that arrives over HTTP and is finished in a worker has to be
    followable end to end. The HTTP hop logs its own request id; this uses the
    Celery task id as the correlation key for the second half.
    """
    bind_request_context(request_id=task_id or str(new_id()))
    if task is not None:
        log.info("task.started", task_name=task.name, task_id=task_id)


@task_postrun.connect
def _clear_task_context(**_kwargs: Any) -> None:
    clear_request_context()
