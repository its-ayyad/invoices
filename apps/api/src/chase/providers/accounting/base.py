"""The `AccountingProvider` seam, and the canonical models that define it.

**Nothing QuickBooks-shaped crosses this module.** No `DocNumber`, no `TotalAmt`,
no `MetaData`, no `realmId` in a service signature. QuickBooks JSON is normalized
inside `providers/accounting/quickbooks/mapper.py` and never escapes it.

That is not style. It is the entire test of whether ARCHITECTURE §11 was
satisfied, and it is enforced mechanically: `tools/lint_provider_imports.py`
fails CI if anything under `services/`, `api/`, `policy/`, or `repositories/`
imports the QuickBooks package. A Xero adapter later implements this same
protocol with its own mapper, and nothing in `services/` changes.

Note the asymmetry the protocol has to tolerate: QuickBooks webhooks notify
*that* an entity changed, not *what* it changed to. So `parse_webhook` returns
change notifications and the sync path re-fetches. A provider that sent full
payloads still fits -- it can return notifications and let the fetch be a cache
hit. Designing for the richer provider would have made the poorer one
unimplementable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, ClassVar, Protocol, runtime_checkable

from chase.models.enums import AccountingProviderName, InvoiceStatus

# ---------------------------------------------------------------------------
# Credentials and connection context
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProviderTokens:
    """A token pair as the provider just issued it.

    ``refresh_token`` is **not optional**, and that is deliberate for QuickBooks:
    its refresh tokens rotate, so every refresh response carries a *new* one that
    must be persisted or the connection dies. Making the field optional would
    invite a caller to ignore it.
    """

    access_token: str
    refresh_token: str
    access_token_expires_at: datetime
    #: Providers vary on whether they report this. ``None`` means "unknown",
    #: which the keep-alive sweep must treat as "refresh on the normal cadence"
    #: rather than as "never expires".
    refresh_token_expires_at: datetime | None = None
    scopes: tuple[str, ...] = ()

    def __repr__(self) -> str:
        # Never let a token reach a log line, an exception, or a debugger repr.
        return (
            f"<ProviderTokens access=... refresh=... "
            f"expires={self.access_token_expires_at.isoformat()}>"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class ConnCtx:
    """What a provider call needs to know, and nothing more.

    Carries no ORM object and no session: a provider is the only layer that does
    outbound network I/O and it must not be able to touch the database.
    """

    organization_id: Any
    connection_id: Any
    external_company_id: str
    access_token: str

    def __repr__(self) -> str:
        return f"<ConnCtx org={self.organization_id} company={self.external_company_id}>"

    __str__ = __repr__


# ---------------------------------------------------------------------------
# Canonical records
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RawCustomer:
    external_id: str
    name: str
    company_name: str | None = None
    email: str | None = None
    phone: str | None = None
    currency: str | None = None
    #: The provider's own creation time -- the authoritative "customer since"
    #: date. Distinct from when *Chase* first saw them, which is ours to record.
    provider_created_at: datetime | None = None
    provider_updated_at: datetime | None = None
    deleted: bool = False


@dataclass(frozen=True, slots=True)
class RawInvoice:
    """A provider invoice, normalized.

    ``due_date`` is **nullable** and ``status`` is provider payment state only --
    there is no OVERDUE member. Overdue-ness is derived per request in the
    organization's timezone, and a null due date yields a null ``days_overdue``,
    never ``0`` (DATA_MODEL §4.4).
    """

    external_id: str
    customer_external_id: str
    amount: Decimal
    balance: Decimal
    currency: str
    status: InvoiceStatus
    invoice_number: str | None = None
    issue_date: date | None = None
    due_date: date | None = None
    payment_link: str | None = None
    provider_updated_at: datetime | None = None
    deleted: bool = False


@dataclass(frozen=True, slots=True)
class RawPayment:
    """One invoice-linked allocation.

    A provider payment spanning three invoices becomes three ``RawPayment``
    records sharing an ``external_id`` and differing in ``invoice_external_id``.
    That is why the invoice is part of the natural key -- without it the three
    would collide on re-sync and two would vanish, silently understating what the
    customer paid.

    ``invoice_external_id`` is ``None`` for an unapplied payment (a credit on
    account). Those are real money and are kept, not dropped.
    """

    external_id: str
    customer_external_id: str
    amount: Decimal
    currency: str
    invoice_external_id: str | None = None
    paid_at: datetime | None = None
    provider_updated_at: datetime | None = None
    deleted: bool = False


# ---------------------------------------------------------------------------
# Paging and change notifications
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SyncCursor:
    """Where a sync got to. Persisted verbatim into ``sync_jobs.cursor``.

    Provider-neutral on purpose: ``position`` means "start position" to
    QuickBooks and would mean a continuation token elsewhere. The sync service
    treats it as opaque, so a different adapter needs no schema change.
    """

    position: int = 1
    #: Incremental watermark. ``None`` means "full sync".
    changed_since: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "changed_since": self.changed_since.isoformat() if self.changed_since else None,
            "extra": self.extra,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> SyncCursor:
        if not data:
            return cls()
        raw = data.get("changed_since")
        return cls(
            position=int(data.get("position", 1)),
            changed_since=datetime.fromisoformat(raw) if raw else None,
            extra=dict(data.get("extra") or {}),
        )


@dataclass(frozen=True, slots=True)
class Page[T]:
    """One page of results, plus how to ask for the next.

    ``next_cursor`` is ``None`` exactly when the provider has no more data. The
    sync loop must not infer completion from an empty page alone -- some
    providers return a short page mid-stream.
    """

    items: tuple[T, ...]
    next_cursor: SyncCursor | None


@dataclass(frozen=True, slots=True)
class ChangeNotification:
    """A webhook told us *something* changed. It did not tell us what to.

    ``event_id`` is the provider's own event identifier and is the idempotency
    key (QB3a): it goes straight into ``webhook_events.external_event_id``, where
    Phase 1's ``U (provider, external_event_id)`` collapses duplicate deliveries.

    Canonical rather than QuickBooks-specific -- any provider supplying an event
    id fits, and one that does not would have to derive a stable key inside its
    own adapter rather than pushing that problem up into the domain.
    """

    external_company_id: str
    entity: str
    external_id: str
    operation: str
    event_id: str
    changed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CompanyInfo:
    external_company_id: str
    name: str | None = None


# ---------------------------------------------------------------------------
# The protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class AccountingProvider(Protocol):
    """Services depend on this. They never import a concrete adapter."""

    name: ClassVar[AccountingProviderName]

    # -- OAuth ------------------------------------------------------------
    def authorization_url(self, state: str, code_challenge: str) -> str: ...
    async def exchange_code(self, code: str, realm_id: str) -> ProviderTokens: ...
    async def refresh_tokens(self, refresh_token: str) -> ProviderTokens: ...
    async def revoke(self, refresh_token: str) -> None: ...

    # -- Reads ------------------------------------------------------------
    async def fetch_company(self, ctx: ConnCtx) -> CompanyInfo: ...
    async def fetch_customers(self, ctx: ConnCtx, cursor: SyncCursor) -> Page[RawCustomer]: ...
    async def fetch_invoices(self, ctx: ConnCtx, cursor: SyncCursor) -> Page[RawInvoice]: ...
    async def fetch_payments(self, ctx: ConnCtx, cursor: SyncCursor) -> Page[RawPayment]: ...

    # -- Webhooks ---------------------------------------------------------
    def verify_webhook(self, body: bytes, headers: dict[str, str]) -> bool: ...
    def parse_webhook(self, body: bytes) -> list[ChangeNotification]: ...


class ProviderError(Exception):
    """Base for adapter failures that the sync layer must distinguish."""


class ProviderAuthError(ProviderError):
    """401/403 -- the credential is bad. Refresh once, then give up."""


class ProviderRateLimitedError(ProviderError):
    """429. Carries the provider's own hint about when to come back."""

    def __init__(self, retry_after_seconds: int | None = None) -> None:
        super().__init__("provider rate limited")
        self.retry_after_seconds = retry_after_seconds


class ProviderUnavailableError(ProviderError):
    """5xx or a transport failure. Retryable, and it leaves a job PARTIAL.

    Not to be confused with :class:`chase.core.errors.ProviderUnavailableError`,
    which is the 503 an API *response* carries. This one is an adapter-layer
    signal the sync service interprets; it never reaches a client. They share a
    name because they describe the same condition at two different layers --
    import the one belonging to the layer you are in.
    """
