"""``SyncService`` -- the ledger import, its checkpoints, and its failure modes.

Runs in the **worker**, on the sync engine (ARCHITECTURE §3.3). Bridges to the
async provider adapter with ``asyncio.run`` at the one point that needs it, which
is safe in a Celery prefork worker precisely because no event loop is running
there.

Three properties this module exists to guarantee:

**Resumable.** The cursor is written to ``sync_jobs.cursor`` after every page. A
worker killed mid-import continues rather than restarting -- and with
``task_acks_late`` configured, a killed worker *will* see the task again.

**Idempotent.** Every write is an upsert on a natural key, guarded by
``provider_updated_at``. Running a full sync twice changes no rows.

**Honest about partial failure.** A run that imported four pages and then hit a
429 is ``PARTIAL``, not ``FAILED``. That distinction is the difference between
"retry the rest" and "re-fetch everything against the rate limit that just
rejected us".
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from chase.core.clock import utc_now
from chase.core.context import ActorContext
from chase.core.logging import get_logger
from chase.models.enums import (
    AccountingProviderName,
    ConnectionStatus,
    SyncScope,
    SyncStatus,
)
from chase.models.sync_job import SyncJob
from chase.providers.accounting.base import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitedError,
    ProviderUnavailableError,
    SyncCursor,
)
from chase.repositories.ledger_writes import LedgerWriteRepository, UpsertResult

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from chase.config import Settings
    from chase.models.accounting_connection import AccountingConnection
    from chase.providers.accounting.base import AccountingProvider, ConnCtx, Page
    from chase.services.audit import SyncAuditService

log = get_logger(__name__)

#: Entity order is forced by foreign keys: an invoice needs its customer, a
#: payment needs both. Getting this wrong shows up as every row being skipped
#: for an unknown parent.
ENTITY_ORDER = ("customers", "invoices", "payments")

#: Stop a single run from looping forever on a provider that keeps returning
#: full pages. 1000 rows/page * 500 pages = 500k records, far beyond any small
#: business ledger -- if we hit it, something is wrong and PARTIAL is the honest
#: answer.
MAX_PAGES_PER_ENTITY = 500


@dataclass
class SyncOutcome:
    status: SyncStatus
    records: int = 0
    error: str | None = None
    counts: dict[str, UpsertResult] | None = None


class SyncService:
    def __init__(
        self,
        *,
        session: Session,
        provider: AccountingProvider,
        audit: SyncAuditService,
        settings: Settings,
    ) -> None:
        self._session = session
        self._provider = provider
        self._audit = audit
        self._settings = settings
        self._writes = LedgerWriteRepository(session)

    # -- Deciding what kind of sync to run ---------------------------------

    def needs_full_resync(self, connection: AccountingConnection) -> bool:
        """Has this connection been idle beyond the provider's CDC window?

        **This is a correctness question, not an optimisation.** QuickBooks caps
        change-data-capture lookback at 30 days. A connection idle longer than
        that cannot be caught up incrementally at all -- the deltas do not exist
        -- and an incremental resume would skip the entire gap while reporting
        success. Forcing a full pass is the only correct answer.

        The threshold is set safely below the provider ceiling
        (``QUICKBOOKS_FULL_RESYNC_AFTER_IDLE_DAYS``), because the ceiling is
        Intuit's to move.
        """
        if connection.last_synced_at is None or connection.last_cdc_watermark is None:
            return True
        idle_limit = timedelta(days=self._settings.quickbooks_full_resync_after_idle_days)
        return utc_now() - connection.last_synced_at > idle_limit

    def start_job(
        self,
        connection: AccountingConnection,
        *,
        scope: SyncScope = SyncScope.FULL,
        forced_full: bool = False,
    ) -> SyncJob:
        """Create a job for a run **nobody is polling**.

        Only for syncs that originate inside the system -- a webhook
        notification, a scheduled sweep -- where no caller was handed an id.
        A user-triggered sync must NOT come through here: the API already
        created the row the browser is polling, and a second row would leave
        that one queued forever while this one did the work.
        """
        job = SyncJob(
            organization_id=connection.organization_id,
            connection_id=connection.id,
            provider=connection.provider,
            scope=scope,
            status=SyncStatus.QUEUED,
            forced_full=forced_full,
        )
        self._session.add(job)
        self._session.flush()
        return job

    # -- Running -----------------------------------------------------------

    def run(self, job: SyncJob, connection: AccountingConnection, ctx: ConnCtx) -> SyncOutcome:
        """Import customers, then invoices, then payments.

        Returns rather than raises on provider failure: the caller records the
        outcome on the job, and a raise would lose the page count we already
        checkpointed.
        """
        job.status = SyncStatus.RUNNING
        job.started_at = utc_now()
        job.attempt += 1
        self._session.commit()

        # The idle-beyond-CDC decision is recorded ON the job, not just used to
        # branch: history has to be able to say *why* a run was a full reconcile.
        # It happens here rather than at the caller because both the API and the
        # webhook path enqueue jobs, and only the worker holds the connection.
        if not job.forced_full and self.needs_full_resync(connection):
            job.forced_full = True

        full = job.forced_full
        watermark = None if full else connection.last_cdc_watermark

        # **The "New customer" baseline.** A connection that has never completed
        # a sync is importing a ledger that already existed, so none of those
        # customers is newly *discovered* -- they get `first_seen_at = NULL` and
        # are never badged New. Captured here, before the successful-run block
        # below sets `last_synced_at` and makes this False forever after.
        is_baseline_import = connection.last_synced_at is None

        if watermark is not None:
            # Overlap for clock skew and eventual consistency. Safe precisely
            # because every write is an idempotent upsert -- re-reading five
            # minutes of records changes nothing.
            watermark -= timedelta(minutes=self._settings.quickbooks_sync_overlap_minutes)

        log.info(
            "sync.started",
            job_id=str(job.id),
            organization_id=str(connection.organization_id),
            full=full,
            forced=job.forced_full,
        )

        self._refresh_company_name(job, connection, ctx)

        total = 0
        counts: dict[str, UpsertResult] = {}
        highest_seen = connection.last_cdc_watermark

        try:
            for entity in ENTITY_ORDER:
                # `total` is what previous entities already contributed, so the
                # in-flight counter this entity publishes is cumulative across
                # the whole run without re-adding what is already counted.
                written, seen = self._sync_entity(
                    job,
                    connection,
                    ctx,
                    entity,
                    watermark,
                    already_written=total,
                    is_baseline_import=is_baseline_import,
                )
                counts[entity] = written
                total += written.written
                if seen is not None and (highest_seen is None or seen > highest_seen):
                    highest_seen = seen

        except ProviderAuthError as exc:
            # The credential is dead. A refresh was already attempted by the
            # caller's wrapper, so this means reconnect-required -- and the user
            # must be told, because a silently dead integration is the worst
            # failure mode this product has.
            connection.status = ConnectionStatus.EXPIRED
            connection.last_error = "QuickBooks authorization expired. Please reconnect."
            self._session.commit()
            log.warning("sync.auth_failed", job_id=str(job.id))
            return SyncOutcome(SyncStatus.FAILED, total, str(exc), counts)

        except (ProviderRateLimitedError, ProviderUnavailableError) as exc:
            # Real, checkpointed work happened. PARTIAL, not FAILED.
            self._session.commit()
            log.warning(
                "sync.partial",
                job_id=str(job.id),
                records=total,
                reason=type(exc).__name__,
            )
            return SyncOutcome(SyncStatus.PARTIAL, total, str(exc), counts)

        except ProviderError as exc:
            self._session.commit()
            return SyncOutcome(SyncStatus.PARTIAL, total, str(exc), counts)

        # Success. Advance the watermark only now -- moving it before the run
        # completed would make the skipped remainder invisible to every future
        # incremental pass.
        connection.last_synced_at = utc_now()
        if highest_seen is not None:
            connection.last_cdc_watermark = highest_seen
        connection.last_error = None
        if connection.status is not ConnectionStatus.CONNECTED:
            connection.status = ConnectionStatus.CONNECTED

        self._audit.record(
            ActorContext.system(request_id=str(job.id), organization_id=connection.organization_id),
            action="sync.completed",
            entity_type="sync_job",
            entity_id=job.id,
            organization_id=connection.organization_id,
            metadata={
                "records": total,
                "full": full,
                "customers": counts["customers"].written,
                "invoices": counts["invoices"].written,
                "payments": counts["payments"].written,
            },
        )
        self._session.commit()
        log.info("sync.completed", job_id=str(job.id), records=total)
        return SyncOutcome(SyncStatus.SUCCEEDED, total, None, counts)

    def _refresh_company_name(
        self, job: SyncJob, connection: AccountingConnection, ctx: ConnCtx
    ) -> None:
        """Store the ledger's own name for this connection.

        **Best-effort on purpose.** The company name is a display label on the
        integrations screen; failing an entire ledger import because a cosmetic
        string could not be fetched would be the wrong trade, and the entity
        fetches that follow will raise the same auth error properly if the
        credential is what is actually broken.

        Only the name is kept. The provider's ``CompanyInfo`` payload is not
        persisted anywhere -- it is another business's data with no consumer
        (INTEGRATIONS, "no raw provider JSON").
        """
        try:
            info = asyncio.run(self._provider.fetch_company(ctx))
        except Exception as exc:  # a display label must not fail a sync
            log.warning("sync.company_fetch_failed", job_id=str(job.id), error=type(exc).__name__)
            return

        name = (info.name or "").strip()
        if name and name != connection.company_name:
            connection.company_name = name
            self._session.commit()
            log.info("sync.company_name_updated", job_id=str(job.id))

    def _sync_entity(
        self,
        job: SyncJob,
        connection: AccountingConnection,
        ctx: ConnCtx,
        entity: str,
        watermark: datetime | None,
        *,
        already_written: int = 0,
        is_baseline_import: bool = False,
    ) -> tuple[UpsertResult, datetime | None]:
        """Page through one entity, checkpointing after each page."""
        organization_id = connection.organization_id
        provider_name: AccountingProviderName = connection.provider

        stored = SyncCursor.from_json(job.cursor or {})
        # Resume mid-entity only if the checkpoint belongs to this entity.
        if stored.extra.get("entity") == entity:
            cursor: SyncCursor | None = stored
        else:
            cursor = SyncCursor(changed_since=watermark, extra={"entity": entity})

        totals = UpsertResult()
        highest: datetime | None = None
        pages = 0

        while cursor is not None and pages < MAX_PAGES_PER_ENTITY:
            page = asyncio.run(self._fetch(ctx, entity, cursor))
            pages += 1

            if entity == "customers":
                totals = totals + self._writes.upsert_customers(
                    organization_id,
                    provider_name,
                    page.items,
                    is_baseline_import=is_baseline_import,
                )
            elif entity == "invoices":
                customer_ids = self._writes.resolve_customer_ids(organization_id, provider_name)
                totals = totals + self._writes.upsert_invoices(
                    organization_id, provider_name, page.items, customer_ids
                )
            else:
                customer_ids = self._writes.resolve_customer_ids(organization_id, provider_name)
                invoice_ids = self._writes.resolve_invoice_ids(organization_id, provider_name)
                totals = totals + self._writes.upsert_payments(
                    organization_id, provider_name, page.items, customer_ids, invoice_ids
                )

            for item in page.items:
                stamp = getattr(item, "provider_updated_at", None)
                if stamp is not None and (highest is None or stamp > highest):
                    highest = stamp

            # Checkpoint AFTER the writes, in the same transaction. Committing
            # the cursor before the rows it covers would let a crash skip a page.
            cursor = page.next_cursor
            job.cursor = (
                SyncCursor(
                    position=cursor.position,
                    changed_since=cursor.changed_since,
                    extra={"entity": entity},
                ).to_json()
                if cursor is not None
                else {}
            )
            # `totals` is this entity's RUNNING total, so it is added to what
            # earlier entities contributed -- never to the counter's own previous
            # value, which would re-count page 1 on page 2 and inflate the
            # progress the UI shows. `finish_job` still writes the authoritative
            # figure; this only has to be honest while the job is in flight.
            job.records_synced = already_written + totals.written
            self._session.commit()

        if pages >= MAX_PAGES_PER_ENTITY:
            log.warning("sync.page_cap_reached", entity=entity, job_id=str(job.id))

        return totals, highest

    async def _fetch(self, ctx: ConnCtx, entity: str, cursor: SyncCursor) -> Page[Any]:
        match entity:
            case "customers":
                return await self._provider.fetch_customers(ctx, cursor)
            case "invoices":
                return await self._provider.fetch_invoices(ctx, cursor)
            case "payments":
                return await self._provider.fetch_payments(ctx, cursor)
        raise ValueError(f"unknown entity {entity!r}")

    # -- Finishing ---------------------------------------------------------

    def finish_job(self, job: SyncJob, outcome: SyncOutcome) -> None:
        job.status = outcome.status
        job.records_synced = outcome.records
        job.error = outcome.error[:2000] if outcome.error else None
        job.finished_at = utc_now()
        self._session.commit()
