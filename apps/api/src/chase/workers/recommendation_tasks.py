"""Recommendation generation, in the background where it belongs.

**Nothing on a read path ever generates.** Opening the Action Center, loading an
invoice, or refreshing the dashboard must never call a model: it would make page
load depend on a third party's latency, and it would let a user with a refresh
key spend an organization's whole budget by holding it down. Generation happens
here, on an explicit trigger or a nightly sweep, and the API only ever *reads*
what these tasks wrote.

**Scoped by construction**, exactly as the metrics task is: ``organization_id``
is the first argument and the session is opened inside
``sync_session_scope(org_id)``, so the RLS GUC is set before a row is touched.

**The sweep is deliberately narrow.** It considers only collectable invoices,
and the ``fact_hash`` gate inside ``RecommendationService`` then skips every one
whose decision inputs have not materially moved. A ledger where nothing changed
overnight therefore costs a handful of indexed queries and **zero** tokens.

Async lives inside the task via ``asyncio.run`` rather than being spread through
it: the service is async because a provider call is I/O, while Celery and the
database session here are sync. One boundary, in one place.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from sqlalchemy import select

from chase.core.logging import get_logger
from chase.db.session import sync_session_scope
from chase.models.enums import InvoiceStatus
from chase.models.invoice import Invoice
from chase.services.recommendations import build_recommendation_service
from chase.workers.celery_app import celery_app

log = get_logger(__name__)

#: A cap on one sweep, so a large ledger cannot turn a nightly job into an
#: unbounded run against a rate-limited provider. What is not reached tonight is
#: reached on the next pass, in the same deterministic order.
SWEEP_LIMIT = 200


@celery_app.task(name="chase.workers.recommendation_tasks.generate_recommendation", bind=True)
def generate_recommendation(
    self: Any, organization_id: str, invoice_id: str, *, force: bool = False
) -> dict[str, Any] | None:
    """Decide what to do about one invoice.

    ``force`` is the user's explicit "regenerate" and bypasses the
    ``fact_hash`` gate. It does **not** bypass the budget: a ceiling a user can
    click past is not a ceiling.
    """
    org_uuid = uuid.UUID(organization_id)
    inv_uuid = uuid.UUID(invoice_id)

    with sync_session_scope(org_uuid) as session:
        service = build_recommendation_service(session)
        result = asyncio.run(service.generate(org_uuid, inv_uuid, force=force))
        # `sync_session_scope` deliberately leaves the transaction boundary to
        # its caller: supersession and insertion must land together, and the
        # task is the only thing that knows the unit of work is finished.
        session.commit()

    if result is None:
        log.info("ai.invoice_absent", organization_id=organization_id, invoice_id=invoice_id)
        return None

    log.info(
        "ai.recommendation_generated",
        organization_id=organization_id,
        invoice_id=invoice_id,
        action=result.action,
        source=result.source.value,
        short_circuited=result.short_circuited,
        budget_blocked=result.budget_blocked,
        reused_existing=result.reused_existing,
        guard_outcome=result.guard_outcome.value,
        violations=result.violations,
    )
    return {
        "recommendation_id": str(result.recommendation_id),
        "action": result.action,
        "source": result.source.value,
        "short_circuited": result.short_circuited,
        "budget_blocked": result.budget_blocked,
        "reused_existing": result.reused_existing,
    }


@celery_app.task(name="chase.workers.recommendation_tasks.sweep_organization", bind=True)
def sweep_organization(self: Any, organization_id: str, limit: int = SWEEP_LIMIT) -> int:
    """Refresh recommendations across one organization's collectable invoices.

    Enqueues per-invoice tasks rather than doing the work inline, so one slow or
    failing invoice cannot stall the rest and each unit retries independently.
    """
    org_uuid = uuid.UUID(organization_id)

    with sync_session_scope(org_uuid) as session:
        invoice_ids = (
            session.execute(
                select(Invoice.id)
                .where(
                    Invoice.organization_id == org_uuid,
                    Invoice.status.in_((InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID)),
                    Invoice.balance > 0,
                    Invoice.deleted_at.is_(None),
                )
                # Oldest due date first: the invoices most likely to need a
                # decision are the ones that reach the cap, not the newest ones.
                .order_by(Invoice.due_date.asc().nullslast(), Invoice.id)
                .limit(limit)
            )
            .scalars()
            .all()
        )

    for invoice_id in invoice_ids:
        generate_recommendation.delay(organization_id, str(invoice_id))

    log.info("ai.sweep_enqueued", organization_id=organization_id, count=len(invoice_ids))
    return len(invoice_ids)


@celery_app.task(name="chase.workers.recommendation_tasks.sweep_all_organizations", bind=True)
def sweep_all_organizations(self: Any) -> int:
    """The nightly pass, per organization.

    Reads ``organizations`` **unscoped and deliberately** -- it is the one table
    with no RLS policy, because a per-org sweep has to discover which orgs exist
    before it can scope anything. This is the same shape as the Phase 3.5 fix:
    a system sweep that opened one unscoped session and then queried org-owned
    tables saw zero rows and silently did nothing.
    """
    from chase.models.organization import Organization

    with sync_session_scope() as session:
        # lint-org-scope: unscoped -- discovering which organizations exist is
        # the one query that cannot itself be organization-scoped.
        organization_ids = (
            session.execute(select(Organization.id).where(Organization.deleted_at.is_(None)))
            .scalars()
            .all()
        )

    for organization_id in organization_ids:
        sweep_organization.delay(str(organization_id))

    log.info("ai.nightly_sweep_enqueued", organizations=len(organization_ids))
    return len(organization_ids)


__all__ = ["generate_recommendation", "sweep_all_organizations", "sweep_organization"]
