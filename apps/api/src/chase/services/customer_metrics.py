"""``CustomerMetricsService`` -- orchestrates the behavioural cache recompute.

Runs in a Celery worker on the synchronous session, triggered by a completed
sync. Deliberately thin: the queries live in ``repositories/metrics.py`` and the
three-invoice threshold lives there too, in exactly one place.

**The cache is never a source.** Money shown next to an invoice comes from the
invoice row. If this recompute fails, the customer list is slightly out of date
and ``metrics_computed_at`` says so; if the cache were authoritative, a failure
would silently misstate what someone owes.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from chase.core.logging import get_logger
from chase.repositories.metrics import MetricsRepository
from chase.services.receivables import today_in

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

log = get_logger(__name__)


class CustomerMetricsService:
    def __init__(self, session: Session) -> None:
        self._session = session
        self._metrics = MetricsRepository(session)

    def recompute(
        self,
        organization_id: uuid.UUID,
        customer_ids: Sequence[uuid.UUID],
        *,
        organization_timezone: str,
        organization_currency: str,
    ) -> int:
        """Recompute and persist the cache for the named customers.

        Returns how many rows were written. An empty ``customer_ids`` is a
        no-op rather than an implicit "recompute everything": a sweep across a
        whole organization is a different operation with a different cost, and
        it should have to be asked for explicitly.
        """
        if not customer_ids:
            return 0

        today = today_in(organization_timezone)
        metrics = self._metrics.compute(
            organization_id,
            customer_ids,
            today=today,
            organization_currency=organization_currency,
        )
        written = self._metrics.apply(organization_id, metrics)

        with_statistics = sum(1 for m in metrics if m.payment_reliability_score is not None)
        log.info(
            "metrics.recomputed",
            organization_id=str(organization_id),
            customers=written,
            # Deliberately visible: on a fresh ledger this is usually 0, and
            # that is the expected state rather than a failure.
            with_statistics=with_statistics,
        )
        return written
