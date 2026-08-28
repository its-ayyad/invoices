"""Integration DTOs.

Note what is absent: no token, no ciphertext, no key version, and no
`external_company_id` in any request body. The organization is resolved from the
caller's membership, and the realm is bound at callback time from the provider's
own redirect -- there is no client-supplied identifier anywhere in this surface
to tamper with (API 2).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from chase.models.enums import AccountingProviderName, ConnectionStatus, SyncScope, SyncStatus
from chase.schemas.base import RequestModel, ResponseModel


class ConnectResponse(ResponseModel):
    """The URL the browser is sent to for consent."""

    authorization_url: str


class SyncCountsResponse(ResponseModel):
    customers: int
    invoices: int
    payments: int


class AccountingConnectionResponse(ResponseModel):
    id: uuid.UUID
    provider: AccountingProviderName
    status: ConnectionStatus
    #: Display only. The realm id itself is deliberately not exposed: clients
    #: have no use for it and it identifies the customer's QuickBooks company.
    company_name: str | None
    connected_at: datetime
    last_synced_at: datetime | None
    #: Plain-language cause when status is ERROR or EXPIRED. Never a provider
    #: stack trace -- this is rendered to a business owner.
    last_error: str | None
    counts: SyncCountsResponse
    #: The sync currently queued or running for this connection, if any.
    #:
    #: Exists so the client can observe an import it did not start -- notably
    #: the automatic first sync after OAuth, where the browser was redirected
    #: back from Intuit and never saw a job id. Without this the only way to
    #: learn the import had finished was to reload the page.
    #:
    #: `None` once the job reaches a terminal state, which is the client's
    #: signal to stop polling and refresh its counts.
    active_sync_job: SyncJobResponse | None = None


class IntegrationsStatusResponse(ResponseModel):
    """What `/settings/integrations` renders.

    `email` is declared now and always None: Gmail is Phase 5. Declaring it
    keeps the client contract stable so the UI needs no reshaping later.
    """

    accounting: AccountingConnectionResponse | None
    email: None = None


class SyncJobResponse(ResponseModel):
    id: uuid.UUID
    scope: SyncScope
    status: SyncStatus
    records_synced: int
    forced_full: bool
    error: str | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


class SyncJobListResponse(ResponseModel):
    data: list[SyncJobResponse]


class TriggerSyncRequest(RequestModel):
    """`full=true` forces a complete re-import rather than an incremental pass.

    Exposed because a user who suspects Chase is out of step with QuickBooks
    needs a way to force reconciliation without waiting for the idle-window
    trigger.
    """

    full: bool = False
