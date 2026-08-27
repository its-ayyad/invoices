"""The customer-metrics recompute task.

Runs on the **sync** engine, like every other Celery task here: async SQLAlchemy
inside a prefork worker corrupts the event loop (ARCHITECTURE 3.3).

**Scoped by construction.** ``organization_id`` is the first argument and the
session is opened inside ``sync_session_scope(org_id)``, so the RLS GUC is set
before a row is touched. There is deliberately no "recompute everything"
variant: a recompute that ran unscoped would write one tenant's statistics onto
another's customers, which corrupts stored data rather than merely leaking a
read -- the worst failure mode available in this phase.
"""

from __future__ import annotations

import uuid
from typing import Any

from chase.core.logging import get_logger
from chase.db.session import sync_session_scope
from chase.services.customer_metrics import CustomerMetricsService
from chase.workers.celery_app import celery_app

log = get_logger(__name__)


@celery_app.task(name="chase.workers.metrics_tasks.recompute_customer_metrics", bind=True)
def recompute_customer_metrics(self: Any, organization_id: str, customer_ids: list[str]) -> int:
    """Refresh the behavioural cache for customers a sync just touched.

    Enqueued with the ids that actually changed rather than the whole ledger:
    the work should be proportional to what moved, not to how many customers
    exist.
    """
    org_uuid = uuid.UUID(organization_id)
    ids = [uuid.UUID(value) for value in customer_ids]
    if not ids:
        return 0

    with sync_session_scope(org_uuid) as session:
        from chase.models.organization import Organization

        organization = session.get(Organization, org_uuid)
        if organization is None:
            # RLS hides another tenant's organization, and a deleted one is
            # genuinely gone. Either way there is nothing to compute against.
            log.error("metrics.organization_missing", organization_id=organization_id)
            return 0

        service = CustomerMetricsService(session)
        return service.recompute(
            org_uuid,
            ids,
            organization_timezone=organization.timezone,
            organization_currency=organization.currency,
        )


__all__ = ["recompute_customer_metrics"]
