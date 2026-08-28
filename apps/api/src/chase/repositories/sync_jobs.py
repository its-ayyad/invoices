"""``sync_jobs`` access -- org-scoped."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select

from chase.models.enums import AccountingProviderName, SyncScope, SyncStatus
from chase.models.sync_job import SyncJob

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session

#: How much history the integrations screen shows. Deliberately small: the
#: screen answers "did the last few syncs work?", and a full audit of every run
#: belongs in `audit_logs`, which is append-only and already queryable.
RECENT_LIMIT = 20


class SyncJobRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, organization_id: uuid.UUID, job_id: uuid.UUID) -> SyncJob | None:
        result = await self._session.execute(
            select(SyncJob).where(
                SyncJob.organization_id == organization_id,
                SyncJob.id == job_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_recent(self, organization_id: uuid.UUID) -> Sequence[SyncJob]:
        result = await self._session.execute(
            select(SyncJob)
            .where(SyncJob.organization_id == organization_id)
            .order_by(SyncJob.created_at.desc())
            .limit(RECENT_LIMIT)
        )
        return result.scalars().all()

    async def active_for_connection(
        self, organization_id: uuid.UUID, *, connection_id: uuid.UUID
    ) -> SyncJob | None:
        """The job already queued or running for this connection, if any.

        Served by ``ix_sync_jobs_connection_status``. Used to keep the
        post-OAuth initial import to exactly one enqueue even if the callback is
        somehow reached twice.
        """
        result = await self._session.execute(
            select(SyncJob)
            .where(
                SyncJob.organization_id == organization_id,
                SyncJob.connection_id == connection_id,
                SyncJob.status.in_((SyncStatus.QUEUED, SyncStatus.RUNNING)),
            )
            .order_by(SyncJob.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def active_for_organization(self, organization_id: uuid.UUID) -> SyncJob | None:
        """The sync currently queued or running for this organization, if any.

        Powers the live progress the integrations screen shows for an import the
        browser did not start. Served by ``ix_sync_jobs_connection_status``.
        """
        result = await self._session.execute(
            select(SyncJob)
            .where(
                SyncJob.organization_id == organization_id,
                SyncJob.status.in_((SyncStatus.QUEUED, SyncStatus.RUNNING)),
            )
            .order_by(SyncJob.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def create_queued(
        self,
        organization_id: uuid.UUID,
        *,
        connection_id: uuid.UUID,
        provider: AccountingProviderName,
        forced_full: bool = False,
    ) -> SyncJob:
        """Create **the** row for this run -- the one the client polls AND the
        one the worker executes.

        Created here rather than in the worker so the endpoint has an id to
        return immediately. Its id is then handed to the task, which loads this
        row instead of writing a second one: a worker that created its own job
        would leave the client polling a record nobody ever touches.
        """
        job = SyncJob(
            organization_id=organization_id,
            connection_id=connection_id,
            provider=provider,
            scope=SyncScope.FULL,
            status=SyncStatus.QUEUED,
            forced_full=forced_full,
        )
        self._session.add(job)
        await self._session.flush()
        return job


class SyncSyncJobRepository:
    """``sync_jobs`` on the **synchronous** session.

    The ``Sync`` prefix means "synchronous session" here, as it does on every
    other ``Sync*Repository`` -- not "synchronization". Celery workers must not
    touch async SQLAlchemy (ARCHITECTURE 3.3), and the worker needs to load the
    job the API created for it.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, organization_id: uuid.UUID, job_id: uuid.UUID) -> SyncJob | None:
        return self._session.execute(
            select(SyncJob).where(
                SyncJob.organization_id == organization_id,
                SyncJob.id == job_id,
            )
        ).scalar_one_or_none()
