"""The sync pipeline: idempotency, stale writes, resumption, PARTIAL failure.

These are the Phase 2 exit criteria that a document can assert and only a real
database can settle. Every test runs against real PostgreSQL as the non-owner
role, with a fake provider so CI never depends on Intuit being reachable.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar

import pytest
from sqlalchemy import create_engine, text

from chase.core.clock import utc_now
from chase.models.enums import (
    AccountingProviderName,
    InvoiceStatus,
    SyncStatus,
)
from chase.providers.accounting.base import (
    ChangeNotification,
    CompanyInfo,
    Page,
    ProviderRateLimitedError,
    ProviderTokens,
    RawCustomer,
    RawInvoice,
    RawPayment,
    SyncCursor,
)
from tests.conftest import TEST_DB_NAME, owner_engine

PROVIDER = AccountingProviderName.QUICKBOOKS
OWNER_DSN = f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}"
APP_DSN = f"postgresql+psycopg://chase_app:chase_app@localhost:5432/{TEST_DB_NAME}"

BASE_TIME = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)


class FakeLedgerProvider:
    """A provider with a scriptable ledger and scriptable failures.

    CI must not depend on Intuit's availability. A suite that goes red during a
    vendor incident is a suite people learn to ignore, and then it protects
    nothing.
    """

    # ClassVar, matching the protocol: a bare `name = PROVIDER` is inferred as
    # an instance variable and does NOT satisfy `AccountingProvider`.
    name: ClassVar[AccountingProviderName] = PROVIDER

    def __init__(
        self,
        customers: tuple[RawCustomer, ...] = (),
        invoices: tuple[RawInvoice, ...] = (),
        payments: tuple[RawPayment, ...] = (),
        *,
        page_size: int | None = None,
        fail_on: str | None = None,
        fail_after_pages: int = 0,
        company_name: str | None = "Aurora Holdings Ltd",
        company_error: Exception | None = None,
        observe: Any = None,
    ) -> None:
        self.observe = observe
        self.customers = customers
        self.invoices = invoices
        self.payments = payments
        self.page_size = page_size
        self.fail_on = fail_on
        self.fail_after_pages = fail_after_pages
        self.company_name = company_name
        self.company_error = company_error
        self.company_calls = 0
        self.calls: dict[str, int] = {"customers": 0, "invoices": 0, "payments": 0}

    def _page(self, entity: str, items: tuple[Any, ...], cursor: SyncCursor) -> Page[Any]:
        self.calls[entity] += 1
        if self.observe is not None:
            # Called BEFORE this page is written, so what it reads is whatever
            # the previous pages already committed.
            self.observe()
        if self.fail_on == entity and self.calls[entity] > self.fail_after_pages:
            raise ProviderRateLimitedError(retry_after_seconds=30)

        if self.page_size is None:
            return Page(items=items, next_cursor=None)

        start = cursor.position - 1
        chunk = items[start : start + self.page_size]
        more = start + self.page_size < len(items)
        return Page(
            items=chunk,
            next_cursor=(
                SyncCursor(
                    position=cursor.position + len(chunk),
                    changed_since=cursor.changed_since,
                    extra=cursor.extra,
                )
                if more
                else None
            ),
        )

    async def fetch_company(self, ctx: Any) -> CompanyInfo:
        self.company_calls += 1
        if self.company_error is not None:
            raise self.company_error
        return CompanyInfo(external_company_id=ctx.external_company_id, name=self.company_name)

    async def fetch_customers(self, ctx: Any, cursor: SyncCursor) -> Page[RawCustomer]:
        return self._page("customers", self.customers, cursor)

    async def fetch_invoices(self, ctx: Any, cursor: SyncCursor) -> Page[RawInvoice]:
        return self._page("invoices", self.invoices, cursor)

    async def fetch_payments(self, ctx: Any, cursor: SyncCursor) -> Page[RawPayment]:
        return self._page("payments", self.payments, cursor)

    # -- The rest of the protocol ------------------------------------------
    #
    # Present so this class genuinely satisfies `AccountingProvider` rather than
    # being asserted to. A fake that implements half a protocol type-checks only
    # because someone silenced it, and then it silently stops matching the real
    # seam the day the protocol grows a method. These raise rather than return
    # a plausible value: no sync test should ever reach them, and a stub that
    # quietly succeeded would hide a test driving the wrong code path.

    def authorization_url(self, state: str, code_challenge: str) -> str:
        raise NotImplementedError("FakeLedgerProvider covers reads, not OAuth")

    async def exchange_code(self, code: str, realm_id: str) -> ProviderTokens:
        raise NotImplementedError("FakeLedgerProvider covers reads, not OAuth")

    async def refresh_tokens(self, refresh_token: str) -> ProviderTokens:
        raise NotImplementedError("FakeLedgerProvider covers reads, not OAuth")

    async def revoke(self, refresh_token: str) -> None:
        raise NotImplementedError("FakeLedgerProvider covers reads, not OAuth")

    def verify_webhook(self, body: bytes, headers: dict[str, str]) -> bool:
        raise NotImplementedError("webhook behaviour is covered in test_webhooks_quickbooks")

    def parse_webhook(self, body: bytes) -> list[ChangeNotification]:
        raise NotImplementedError("webhook behaviour is covered in test_webhooks_quickbooks")


def customer(external_id: str, name: str, updated: datetime = BASE_TIME) -> RawCustomer:
    return RawCustomer(
        external_id=external_id,
        name=name,
        email=f"{external_id}@example.com",
        provider_updated_at=updated,
    )


def invoice(
    external_id: str,
    customer_external_id: str,
    amount: str = "1000.00",
    balance: str = "1000.00",
    due: Any = None,
    updated: datetime = BASE_TIME,
) -> RawInvoice:
    return RawInvoice(
        external_id=external_id,
        customer_external_id=customer_external_id,
        amount=Decimal(amount),
        balance=Decimal(balance),
        currency="USD",
        status=InvoiceStatus.OPEN if Decimal(balance) > 0 else InvoiceStatus.PAID,
        invoice_number=f"INV-{external_id}",
        due_date=due,
        provider_updated_at=updated,
    )


def payment(
    external_id: str,
    customer_external_id: str,
    invoice_external_id: str | None,
    amount: str = "500.00",
    updated: datetime = BASE_TIME,
) -> RawPayment:
    return RawPayment(
        external_id=external_id,
        customer_external_id=customer_external_id,
        invoice_external_id=invoice_external_id,
        amount=Decimal(amount),
        currency="USD",
        paid_at=updated,
        provider_updated_at=updated,
    )


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


@pytest.fixture
def sync_env(clean_tables: None) -> Any:
    """An organization with a live connection, ready to sync.

    Built with raw SQL as the owner: this suite is about the sync pipeline, and
    routing every fixture through the HTTP API would make these tests fail for
    reasons that have nothing to do with sync.
    """
    organization_id = uuid.uuid4()
    connection_id = uuid.uuid4()

    engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO organizations (id, name, timezone, currency, default_tone, "
                "approval_mode, min_days_between_reminders) VALUES "
                "(:oid, 'Sync Co', 'UTC', 'USD', 'PROFESSIONAL', 'MANUAL', 5)"
            ),
            {"oid": organization_id},
        )
        connection.execute(
            text(
                "INSERT INTO accounting_connections (id, organization_id, provider, "
                "external_company_id, access_token_ciphertext, refresh_token_ciphertext, "
                "key_version, access_token_expires_at, status, scopes) VALUES "
                "(:cid, :oid, 'QUICKBOOKS', '9130347', '\\x00'::bytea, '\\x00'::bytea, 1, "
                "now() + interval '1 hour', 'CONNECTED', '{}')"
            ),
            {"cid": connection_id, "oid": organization_id},
        )
    engine.dispose()

    return {"organization_id": organization_id, "connection_id": connection_id}


def run_sync(env: dict[str, Any], provider: FakeLedgerProvider, *, forced_full: bool = True) -> Any:
    """Drive SyncService directly against the real database."""
    from chase.config import get_settings
    from chase.db.session import sync_session_scope
    from chase.providers.accounting.base import ConnCtx
    from chase.repositories.accounting_connections import SyncAccountingConnectionRepository
    from chase.repositories.audit_logs import SyncAuditLogRepository
    from chase.services.audit import SyncAuditService
    from chase.services.sync import SyncService

    with sync_session_scope(env["organization_id"]) as session:
        connections = SyncAccountingConnectionRepository(session)
        connection = connections.get(env["organization_id"], env["connection_id"])
        assert connection is not None

        service = SyncService(
            session=session,
            provider=provider,
            audit=SyncAuditService(SyncAuditLogRepository(session)),
            settings=get_settings(),
        )
        ctx = ConnCtx(
            organization_id=connection.organization_id,
            connection_id=connection.id,
            external_company_id=connection.external_company_id,
            access_token="fake-token",
        )
        job = service.start_job(connection, forced_full=forced_full)
        outcome = service.run(job, connection, ctx)
        service.finish_job(job, outcome)
        return outcome


def ledger_rows() -> dict[str, list[dict[str, Any]]]:
    engine = owner_engine()
    with engine.connect() as connection:
        out = {
            table: [
                dict(row)
                for row in connection.execute(
                    # `table` comes from the fixed tuple below, never from input.
                    text(f"SELECT * FROM {table} ORDER BY external_id")
                ).mappings()
            ]
            for table in ("customers", "invoices", "payments")
        }
    engine.dispose()
    return out


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


def test_a_full_sync_imports_customers_invoices_and_payments(sync_env: Any) -> None:
    provider = FakeLedgerProvider(
        customers=(customer("c1", "Aurora Ltd"), customer("c2", "Borealis Ltd")),
        invoices=(invoice("i1", "c1"), invoice("i2", "c2", balance="0.00")),
        payments=(payment("p1", "c2", "i2", amount="1000.00"),),
    )
    outcome = run_sync(sync_env, provider)

    assert outcome.status is SyncStatus.SUCCEEDED
    rows = ledger_rows()
    assert len(rows["customers"]) == 2
    assert len(rows["invoices"]) == 2
    assert len(rows["payments"]) == 1
    assert rows["invoices"][1]["status"] == "PAID"


def test_entities_import_in_foreign_key_order(sync_env: Any) -> None:
    """Invoices need their customer; payments need both.

    If the order were wrong every row would be skipped for an unknown parent --
    and the run would still report SUCCEEDED, which is why this is asserted
    rather than assumed.
    """
    provider = FakeLedgerProvider(
        customers=(customer("c1", "Aurora Ltd"),),
        invoices=(invoice("i1", "c1"),),
        payments=(payment("p1", "c1", "i1"),),
    )
    run_sync(sync_env, provider)

    rows = ledger_rows()
    assert rows["payments"][0]["invoice_id"] is not None
    assert rows["invoices"][0]["customer_id"] is not None


def test_a_null_due_date_survives_the_whole_pipeline(sync_env: Any) -> None:
    """**The case Phases 3 and 4 must meet from day one.**

    `null` and `0` mean different things -- "no due date on record" versus "due
    today" -- and an invoice with no due date must exclude itself from every
    overdue query by SQL's own three-valued logic.
    """
    provider = FakeLedgerProvider(
        customers=(customer("c1", "Aurora Ltd"),),
        invoices=(invoice("i1", "c1", due=None),),
    )
    run_sync(sync_env, provider)

    rows = ledger_rows()
    assert rows["invoices"][0]["due_date"] is None

    engine = owner_engine()
    with engine.connect() as connection:
        overdue = connection.execute(
            text(
                "SELECT count(*) FROM invoices WHERE status IN ('OPEN','PARTIALLY_PAID') "
                "AND balance > 0 AND due_date < CURRENT_DATE"
            )
        ).scalar_one()
    engine.dispose()
    assert overdue == 0, "a null due date must not be treated as overdue"


def test_a_split_payment_becomes_one_row_per_invoice(sync_env: Any) -> None:
    """Why `invoice_id` is part of the payments natural key."""
    provider = FakeLedgerProvider(
        customers=(customer("c1", "Aurora Ltd"),),
        invoices=(invoice("i1", "c1"), invoice("i2", "c1"), invoice("i3", "c1")),
        payments=(
            payment("p1", "c1", "i1", amount="100.00"),
            payment("p1", "c1", "i2", amount="200.00"),
            payment("p1", "c1", "i3", amount="300.00"),
        ),
    )
    run_sync(sync_env, provider)

    rows = ledger_rows()
    assert len(rows["payments"]) == 3
    assert {str(r["external_id"]) for r in rows["payments"]} == {"p1"}
    assert sum(r["amount"] for r in rows["payments"]) == Decimal("600.00")


def test_an_unapplied_payment_is_kept(sync_env: Any) -> None:
    provider = FakeLedgerProvider(
        customers=(customer("c1", "Aurora Ltd"),),
        payments=(payment("p9", "c1", None, amount="250.00"),),
    )
    run_sync(sync_env, provider)

    rows = ledger_rows()
    assert len(rows["payments"]) == 1
    assert rows["payments"][0]["invoice_id"] is None


# ---------------------------------------------------------------------------
# Idempotency and stale writes -- exit criteria
# ---------------------------------------------------------------------------


def test_running_a_full_sync_twice_changes_no_rows(sync_env: Any) -> None:
    """**Exit criterion**, proven by row-hash comparison.

    Every write is an upsert on a natural key, so a re-import must be a no-op.
    Anything else means duplicate ledger rows -- and duplicated money.
    """
    provider = FakeLedgerProvider(
        customers=(customer("c1", "Aurora Ltd"), customer("c2", "Borealis Ltd")),
        invoices=(invoice("i1", "c1"), invoice("i2", "c2")),
        payments=(payment("p1", "c1", "i1"),),
    )

    run_sync(sync_env, provider)

    def fingerprint() -> str:
        engine = owner_engine()
        with engine.connect() as connection:
            value = connection.execute(
                text(
                    "SELECT md5(string_agg(t, '|' ORDER BY t)) FROM ("
                    "  SELECT external_id || amount || balance || status || "
                    "         coalesce(due_date::text,'~') AS t FROM invoices"
                    "  UNION ALL SELECT external_id || name FROM customers"
                    "  UNION ALL SELECT external_id || amount || "
                    "         coalesce(invoice_id::text,'~') FROM payments"
                    ") s"
                )
            ).scalar_one()
        engine.dispose()
        return str(value)

    before = fingerprint()
    run_sync(sync_env, provider)
    after = fingerprint()

    assert before == after, "a second full sync must change nothing"

    rows = ledger_rows()
    assert len(rows["customers"]) == 2
    assert len(rows["invoices"]) == 2
    assert len(rows["payments"]) == 1


def test_an_out_of_order_page_cannot_overwrite_newer_data(sync_env: Any) -> None:
    """**Exit criterion.** The `provider_updated_at` guard, tested directly.

    A retry after a 429, or a webhook-triggered fetch racing a scheduled sweep,
    can deliver an OLDER version of a row second. Without the guard it wins, and
    a balance silently reverts to a figure the customer already paid down.
    """
    newer = BASE_TIME + timedelta(hours=2)
    older = BASE_TIME

    run_sync(
        sync_env,
        FakeLedgerProvider(
            customers=(customer("c1", "Aurora Ltd", updated=newer),),
            invoices=(invoice("i1", "c1", balance="250.00", updated=newer),),
        ),
    )
    assert ledger_rows()["invoices"][0]["balance"] == Decimal("250.0000")

    # The stale page arrives second, claiming the full balance is still owed.
    run_sync(
        sync_env,
        FakeLedgerProvider(
            customers=(customer("c1", "Aurora Ltd", updated=older),),
            invoices=(invoice("i1", "c1", balance="1000.00", updated=older),),
        ),
    )

    assert ledger_rows()["invoices"][0]["balance"] == Decimal("250.0000"), (
        "an older page must not overwrite newer data"
    )


def test_a_newer_page_does_update(sync_env: Any) -> None:
    """The guard must not freeze the ledger -- newer data has to land."""
    run_sync(
        sync_env,
        FakeLedgerProvider(
            customers=(customer("c1", "Aurora Ltd"),),
            invoices=(invoice("i1", "c1", balance="1000.00", updated=BASE_TIME),),
        ),
    )
    run_sync(
        sync_env,
        FakeLedgerProvider(
            customers=(customer("c1", "Aurora Ltd"),),
            invoices=(invoice("i1", "c1", balance="0.00", updated=BASE_TIME + timedelta(hours=5)),),
        ),
    )

    row = ledger_rows()["invoices"][0]
    assert row["balance"] == Decimal("0.0000")
    assert row["status"] == "PAID"


# ---------------------------------------------------------------------------
# Paging, resumption, partial failure
# ---------------------------------------------------------------------------


def test_paging_imports_every_record(sync_env: Any) -> None:
    customers = tuple(customer(f"c{i}", f"Customer {i}") for i in range(1, 26))
    provider = FakeLedgerProvider(customers=customers, page_size=10)

    outcome = run_sync(sync_env, provider)

    assert outcome.status is SyncStatus.SUCCEEDED
    assert len(ledger_rows()["customers"]) == 25
    assert provider.calls["customers"] == 3, "25 records at 10/page is three pages"


def test_a_rate_limit_mid_sync_leaves_the_job_partial_not_failed(sync_env: Any) -> None:
    """**Exit criterion.** Checkpointed work must not be thrown away.

    PARTIAL means "retry the rest"; FAILED would mean re-fetching everything
    against the very rate limit that just rejected us.
    """
    customers = tuple(customer(f"c{i}", f"Customer {i}") for i in range(1, 31))
    provider = FakeLedgerProvider(
        customers=customers, page_size=10, fail_on="customers", fail_after_pages=2
    )

    outcome = run_sync(sync_env, provider)

    assert outcome.status is SyncStatus.PARTIAL
    imported = len(ledger_rows()["customers"])
    assert imported == 20, f"two pages should have landed before the 429, got {imported}"

    engine = owner_engine()
    with engine.connect() as connection:
        job = (
            connection.execute(
                text("SELECT status, cursor FROM sync_jobs ORDER BY created_at DESC LIMIT 1")
            )
            .mappings()
            .one()
        )
    engine.dispose()

    assert job["status"] == "PARTIAL"
    assert job["cursor"], "a PARTIAL job must retain its checkpoint so it can resume"


def test_a_partial_sync_resumes_from_its_checkpoint(sync_env: Any) -> None:
    """**Exit criterion.** Killing a worker mid-sync must not duplicate or skip.

    The second run continues from the stored cursor rather than restarting, and
    because every write is an idempotent upsert the overlap is harmless.
    """
    customers = tuple(customer(f"c{i}", f"Customer {i}") for i in range(1, 31))

    run_sync(
        sync_env,
        FakeLedgerProvider(
            customers=customers, page_size=10, fail_on="customers", fail_after_pages=2
        ),
    )
    assert len(ledger_rows()["customers"]) == 20

    # Restart: the provider is healthy now.
    outcome = run_sync(sync_env, FakeLedgerProvider(customers=customers, page_size=10))

    assert outcome.status is SyncStatus.SUCCEEDED
    assert len(ledger_rows()["customers"]) == 30, "no gaps"

    engine = owner_engine()
    with engine.connect() as connection:
        duplicates = connection.execute(
            text(
                "SELECT count(*) FROM (SELECT external_id FROM customers "
                "GROUP BY external_id HAVING count(*) > 1) d"
            )
        ).scalar_one()
    engine.dispose()
    assert duplicates == 0, "no duplicates"


def test_an_invoice_whose_customer_is_missing_is_skipped_not_orphaned(sync_env: Any) -> None:
    """Skipping beats violating the foreign key or inventing a placeholder."""
    provider = FakeLedgerProvider(
        customers=(customer("c1", "Aurora Ltd"),),
        invoices=(invoice("i1", "c1"), invoice("i2", "c-unknown")),
    )
    outcome = run_sync(sync_env, provider)

    assert outcome.status is SyncStatus.SUCCEEDED
    assert len(ledger_rows()["invoices"]) == 1
    assert outcome.counts is not None
    assert outcome.counts["invoices"].skipped_unknown_parent == 1


# ---------------------------------------------------------------------------
# CDC window -- the correctness constraint
# ---------------------------------------------------------------------------


def test_a_connection_idle_beyond_the_cdc_window_is_forced_to_a_full_resync(
    sync_env: Any,
) -> None:
    """**Exit criterion.** CDC cannot look back further than 30 days.

    A connection idle longer cannot be caught up incrementally at all -- the
    deltas do not exist. An incremental resume would skip the entire gap while
    reporting success, which is the worst possible outcome: silent data loss
    that looks like a healthy sync.
    """
    from chase.config import get_settings
    from chase.db.session import sync_session_scope
    from chase.repositories.accounting_connections import SyncAccountingConnectionRepository
    from chase.repositories.audit_logs import SyncAuditLogRepository
    from chase.services.audit import SyncAuditService
    from chase.services.sync import SyncService

    settings = get_settings()
    stale = utc_now() - timedelta(days=settings.quickbooks_full_resync_after_idle_days + 5)

    engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        connection.execute(
            text(
                "UPDATE accounting_connections SET last_synced_at = :ts, "
                "last_cdc_watermark = :ts WHERE id = :cid"
            ),
            {"ts": stale, "cid": sync_env["connection_id"]},
        )
    engine.dispose()

    with sync_session_scope(sync_env["organization_id"]) as session:
        connections = SyncAccountingConnectionRepository(session)
        conn = connections.get(sync_env["organization_id"], sync_env["connection_id"])
        assert conn is not None

        service = SyncService(
            session=session,
            provider=FakeLedgerProvider(),
            audit=SyncAuditService(SyncAuditLogRepository(session)),
            settings=settings,
        )
        assert service.needs_full_resync(conn) is True


def test_a_recently_synced_connection_stays_incremental(sync_env: Any) -> None:
    from chase.config import get_settings
    from chase.db.session import sync_session_scope
    from chase.repositories.accounting_connections import SyncAccountingConnectionRepository
    from chase.repositories.audit_logs import SyncAuditLogRepository
    from chase.services.audit import SyncAuditService
    from chase.services.sync import SyncService

    engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        connection.execute(
            text(
                "UPDATE accounting_connections SET last_synced_at = now(), "
                "last_cdc_watermark = now() WHERE id = :cid"
            ),
            {"cid": sync_env["connection_id"]},
        )
    engine.dispose()

    with sync_session_scope(sync_env["organization_id"]) as session:
        connections = SyncAccountingConnectionRepository(session)
        conn = connections.get(sync_env["organization_id"], sync_env["connection_id"])
        assert conn is not None
        service = SyncService(
            session=session,
            provider=FakeLedgerProvider(),
            audit=SyncAuditService(SyncAuditLogRepository(session)),
            settings=get_settings(),
        )
        assert service.needs_full_resync(conn) is False


# ---------------------------------------------------------------------------
# Isolation and audit
# ---------------------------------------------------------------------------


def test_sync_writes_are_invisible_without_the_organization_guc(sync_env: Any) -> None:
    """RLS still governs the ledger. Layer 3, on the new tables."""
    run_sync(
        sync_env,
        FakeLedgerProvider(
            customers=(customer("c1", "Aurora Ltd"),), invoices=(invoice("i1", "c1"),)
        ),
    )

    engine = create_engine(APP_DSN, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        for table in ("customers", "invoices", "payments", "sync_jobs"):
            visible = connection.execute(
                # `table` comes from the fixed tuple below, never from input.
                text(f"SELECT count(*) FROM {table}")
            ).scalar_one()
            assert visible == 0, f"{table}: RLS leaked rows with the GUC unset"
    engine.dispose()


def test_a_completed_sync_writes_an_audit_row(sync_env: Any) -> None:
    run_sync(sync_env, FakeLedgerProvider(customers=(customer("c1", "Aurora Ltd"),)))

    engine = owner_engine()
    with engine.connect() as connection:
        row = (
            connection.execute(
                text(
                    "SELECT action, actor_type, metadata FROM audit_logs "
                    "WHERE action = 'sync.completed'"
                )
            )
            .mappings()
            .one()
        )
    engine.dispose()

    assert row["actor_type"] == "SYSTEM"
    assert row["metadata"]["customers"] == 1


# ---------------------------------------------------------------------------
# F1 -- one job per sync, and the worker executes the one the client polls
# ---------------------------------------------------------------------------


def queue_job(env: dict[str, Any], *, forced_full: bool = False) -> uuid.UUID:
    """Write the QUEUED row exactly as the API endpoint does."""
    job_id = uuid.uuid4()
    engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        connection.execute(
            text(
                "INSERT INTO sync_jobs (id, organization_id, connection_id, provider, "
                "scope, status, forced_full) VALUES "
                "(:jid, :oid, :cid, 'QUICKBOOKS', 'FULL', 'QUEUED', :full)"
            ),
            {
                "jid": job_id,
                "oid": env["organization_id"],
                "cid": env["connection_id"],
                "full": forced_full,
            },
        )
    engine.dispose()
    return job_id


def job_rows() -> list[dict[str, Any]]:
    engine = owner_engine()
    with engine.connect() as connection:
        rows = [
            dict(row)
            for row in connection.execute(
                text("SELECT * FROM sync_jobs ORDER BY created_at")
            ).mappings()
        ]
    engine.dispose()
    return rows


@pytest.fixture
def worker_env(sync_env: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Drive the real Celery task body against the real database.

    Two things are stubbed and nothing else: the provider registry (CI must not
    depend on Intuit being reachable) and the token refresh (the fixture's
    connection carries a placeholder ciphertext, and decrypting it is not what
    these tests are about). The job, lock, and session logic under test runs
    unmodified.
    """
    from chase.workers import sync_tasks

    monkeypatch.setattr(sync_tasks, "_refresh_if_needed", lambda *_a, **_k: "fake-token")

    def use(provider: FakeLedgerProvider) -> FakeLedgerProvider:
        monkeypatch.setattr(sync_tasks, "get_accounting_provider", lambda *_a, **_k: provider)
        return provider

    return {**sync_env, "use": use}


def test_the_worker_executes_the_job_it_was_given_and_creates_no_second_row(
    worker_env: Any,
) -> None:
    """**The F1 regression.**

    The API creates the row and returns its id to the browser. A worker that
    creates its own instead leaves the client polling a record nobody ever
    touches -- stuck at QUEUED / 0 records while a different job quietly
    succeeds.
    """
    from chase.workers.sync_tasks import run_accounting_sync

    worker_env["use"](
        FakeLedgerProvider(
            customers=(customer("c1", "Aurora Ltd"), customer("c2", "Borealis Ltd")),
            invoices=(invoice("i1", "c1"),),
        )
    )
    job_id = queue_job(worker_env)

    result = run_accounting_sync(
        organization_id=str(worker_env["organization_id"]),
        connection_id=str(worker_env["connection_id"]),
        job_id=str(job_id),
    )

    assert result == "SUCCEEDED"
    rows = job_rows()
    assert len(rows) == 1, "the worker must not create a second job row"
    assert rows[0]["id"] == job_id, "it must be the row the client is polling"
    assert rows[0]["status"] == "SUCCEEDED"
    assert rows[0]["records_synced"] == 3
    assert rows[0]["started_at"] is not None
    assert rows[0]["finished_at"] is not None


def test_a_worker_that_cannot_take_the_lock_still_terminates_its_job(
    worker_env: Any,
) -> None:
    """A stranded QUEUED row is the same bug from a different direction.

    ``useSyncJob`` polls while the status is QUEUED or RUNNING, so an early
    return that leaves the row untouched spins the browser forever.
    """
    import redis as sync_redis

    from chase.config import get_settings
    from chase.workers.sync_tasks import LOCK_PREFIX, run_accounting_sync

    worker_env["use"](FakeLedgerProvider(customers=(customer("c1", "Aurora Ltd"),)))
    job_id = queue_job(worker_env)

    client = sync_redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
    lock_key = f"{LOCK_PREFIX}{worker_env['connection_id']}"
    client.set(lock_key, "1", ex=60)
    try:
        result = run_accounting_sync(
            organization_id=str(worker_env["organization_id"]),
            connection_id=str(worker_env["connection_id"]),
            job_id=str(job_id),
        )
    finally:
        client.delete(lock_key)
        client.close()

    assert result == "locked"
    row = job_rows()[0]
    assert row["id"] == job_id
    assert row["status"] == "PARTIAL", "terminal, so the client stops polling"
    assert row["error"] is not None
    assert len(ledger_rows()["customers"]) == 0, "the skipped run must import nothing"


def test_a_disconnected_connection_fails_the_job_rather_than_stranding_it(
    worker_env: Any,
) -> None:
    from chase.workers.sync_tasks import run_accounting_sync

    worker_env["use"](FakeLedgerProvider())
    job_id = queue_job(worker_env)

    engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        connection.execute(
            text("UPDATE accounting_connections SET status = 'DISCONNECTED' WHERE id = :cid"),
            {"cid": worker_env["connection_id"]},
        )
    engine.dispose()

    result = run_accounting_sync(
        organization_id=str(worker_env["organization_id"]),
        connection_id=str(worker_env["connection_id"]),
        job_id=str(job_id),
    )

    assert result == "disconnected"
    row = job_rows()[0]
    assert row["status"] == "FAILED"
    assert "Reconnect" in row["error"]


def test_a_redelivered_task_does_not_rerun_a_finished_job(worker_env: Any) -> None:
    """``task_acks_late`` means a killed worker sees the message again.

    Re-running would be harmless for the ledger -- every write is an upsert --
    but it would reopen a job the user already watched finish.
    """
    from chase.workers.sync_tasks import run_accounting_sync

    provider = worker_env["use"](FakeLedgerProvider(customers=(customer("c1", "Aurora Ltd"),)))
    job_id = queue_job(worker_env)
    args = {
        "organization_id": str(worker_env["organization_id"]),
        "connection_id": str(worker_env["connection_id"]),
        "job_id": str(job_id),
    }

    assert run_accounting_sync(**args) == "SUCCEEDED"
    after_first = provider.calls["customers"]

    assert run_accounting_sync(**args) == "SUCCEEDED"
    assert provider.calls["customers"] == after_first, "must not re-fetch"
    assert len(job_rows()) == 1
    assert job_rows()[0]["attempt"] == 1


def test_a_system_initiated_sync_still_creates_its_own_job(worker_env: Any) -> None:
    """Webhooks and scheduled sweeps have no caller holding an id."""
    from chase.workers.sync_tasks import run_accounting_sync

    worker_env["use"](FakeLedgerProvider(customers=(customer("c1", "Aurora Ltd"),)))

    result = run_accounting_sync(
        organization_id=str(worker_env["organization_id"]),
        connection_id=str(worker_env["connection_id"]),
    )

    assert result == "SUCCEEDED"
    rows = job_rows()
    assert len(rows) == 1
    assert rows[0]["status"] == "SUCCEEDED"


def test_a_job_id_the_tenant_cannot_see_is_refused_not_replaced(worker_env: Any) -> None:
    """RLS hides it; the worker must then refuse rather than invent a new row.

    Substituting a fresh job here would reintroduce exactly the second-row bug
    the ``job_id`` parameter exists to remove.
    """
    from chase.workers.sync_tasks import run_accounting_sync

    worker_env["use"](FakeLedgerProvider(customers=(customer("c1", "Aurora Ltd"),)))

    result = run_accounting_sync(
        organization_id=str(worker_env["organization_id"]),
        connection_id=str(worker_env["connection_id"]),
        job_id=str(uuid.uuid4()),
    )

    assert result == "missing_job"
    assert job_rows() == [], "no substitute job, and no import"
    assert len(ledger_rows()["customers"]) == 0


# ---------------------------------------------------------------------------
# F2 -- in-flight progress
# ---------------------------------------------------------------------------


def latest_job_progress() -> int:
    """``records_synced`` as the polling client would see it, mid-run."""
    engine = owner_engine()
    with engine.connect() as connection:
        value = connection.execute(
            text("SELECT records_synced FROM sync_jobs ORDER BY created_at DESC LIMIT 1")
        ).scalar_one()
    engine.dispose()
    return int(value)


def test_in_flight_progress_never_exceeds_what_has_actually_been_written(
    sync_env: Any,
) -> None:
    """**The F2 regression.**

    The counter used to add each entity's *cumulative* total to its own previous
    value, so page 2 re-counted page 1 and 20 records read as 30. The database
    was never wrong -- ``finish_job`` overwrote it -- but every number the user
    watched during the import was inflated.
    """
    observed: list[int] = []
    customers = tuple(customer(f"c{i}", f"Customer {i}") for i in range(1, 26))
    provider = FakeLedgerProvider(
        customers=customers,
        page_size=10,
        observe=lambda: observed.append(latest_job_progress()),
    )

    outcome = run_sync(sync_env, provider)

    assert outcome.status is SyncStatus.SUCCEEDED
    # Three customer pages of 10, 10, 5, then one empty page each for invoices
    # and payments -- read before each page is written. The old arithmetic
    # produced [0, 10, 30, 55, 55] here.
    assert observed == [0, 10, 20, 25, 25], f"progress must be a true running total, got {observed}"
    assert latest_job_progress() == 25


def test_progress_stays_cumulative_across_entities(sync_env: Any) -> None:
    """Each entity continues the count; it neither restarts nor re-adds."""
    observed: list[int] = []
    provider = FakeLedgerProvider(
        customers=(customer("c1", "A"), customer("c2", "B")),
        invoices=(invoice("i1", "c1"), invoice("i2", "c2"), invoice("i3", "c1")),
        payments=(payment("p1", "c1", "i1"),),
        observe=lambda: observed.append(latest_job_progress()),
    )

    outcome = run_sync(sync_env, provider)

    assert observed == [0, 2, 5], "customers, invoices resuming at 2, payments at 5"
    assert outcome.records == 6
    assert latest_job_progress() == 6


def test_the_final_persisted_result_is_still_authoritative(sync_env: Any) -> None:
    """F2 must not disturb what ``finish_job`` writes."""
    provider = FakeLedgerProvider(
        customers=tuple(customer(f"c{i}", f"C{i}") for i in range(1, 13)),
        invoices=(invoice("i1", "c1"),),
        page_size=5,
    )
    outcome = run_sync(sync_env, provider)

    assert outcome.records == 13
    row = job_rows()[-1]
    assert row["records_synced"] == 13
    assert row["status"] == "SUCCEEDED"


# ---------------------------------------------------------------------------
# F3 -- the company name
# ---------------------------------------------------------------------------


def connection_row() -> dict[str, Any]:
    engine = owner_engine()
    with engine.connect() as connection:
        row = dict(
            connection.execute(text("SELECT company_name, status FROM accounting_connections"))
            .mappings()
            .one()
        )
    engine.dispose()
    return row


def test_a_sync_populates_the_company_name(sync_env: Any) -> None:
    """**The F3 regression.** ``fetch_company`` existed and was never called.

    The integrations screen renders the name conditionally, so the empty column
    showed nothing at all rather than failing -- dead code that looked fine.
    """
    provider = FakeLedgerProvider(
        customers=(customer("c1", "Aurora Ltd"),), company_name="Aurora Holdings Ltd"
    )
    run_sync(sync_env, provider)

    assert provider.company_calls == 1
    assert connection_row()["company_name"] == "Aurora Holdings Ltd"


def test_a_company_lookup_failure_does_not_fail_the_sync(sync_env: Any) -> None:
    """A display label must never cost a ledger import."""
    provider = FakeLedgerProvider(
        customers=(customer("c1", "Aurora Ltd"),),
        invoices=(invoice("i1", "c1"),),
        company_error=RuntimeError("company info unavailable"),
    )
    outcome = run_sync(sync_env, provider)

    assert outcome.status is SyncStatus.SUCCEEDED
    assert len(ledger_rows()["invoices"]) == 1
    assert connection_row()["company_name"] is None


def test_a_blank_company_name_does_not_overwrite_a_good_one(sync_env: Any) -> None:
    """Sole traders often have no CompanyName; keep what we already had."""
    run_sync(sync_env, FakeLedgerProvider(company_name="Aurora Holdings Ltd"))
    run_sync(sync_env, FakeLedgerProvider(company_name="   "))

    assert connection_row()["company_name"] == "Aurora Holdings Ltd"


def test_a_renamed_company_is_picked_up_by_the_next_sync(sync_env: Any) -> None:
    run_sync(sync_env, FakeLedgerProvider(company_name="Aurora Ltd"))
    run_sync(sync_env, FakeLedgerProvider(company_name="Aurora Holdings Ltd"))

    assert connection_row()["company_name"] == "Aurora Holdings Ltd"


def test_no_raw_provider_payload_is_stored_alongside_the_company_name(
    sync_env: Any,
) -> None:
    """QB7 still holds: only the name, never the ``CompanyInfo`` body."""
    run_sync(sync_env, FakeLedgerProvider(company_name="Aurora Holdings Ltd"))

    engine = owner_engine()
    with engine.connect() as connection:
        columns = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'accounting_connections'"
                )
            )
        }
    engine.dispose()

    assert not {c for c in columns if "payload" in c or "raw" in c}
