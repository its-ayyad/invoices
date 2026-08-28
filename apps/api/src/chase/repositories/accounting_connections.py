"""``accounting_connections`` access -- org-scoped, with one reasoned exception.

Every accessor takes ``organization_id`` as a mandatory first positional
argument (SECURITY 3, layer 1), and ``tools/lint_org_scope.py`` fails CI on any
query here that omits the matching filter.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from chase.core.clock import utc_now
from chase.models.accounting_connection import AccountingConnection
from chase.models.enums import AccountingProviderName, ConnectionStatus

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session


class AccountingConnectionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_live(
        self, organization_id: uuid.UUID, provider: AccountingProviderName
    ) -> AccountingConnection | None:
        """The organization's current connection, if it has one.

        ``DISCONNECTED`` rows are excluded rather than deleted: audit logs
        reference them, and excluding them is what makes a reconnect possible
        without violating the one-live-connection index.
        """
        result = await self._session.execute(
            select(AccountingConnection).where(
                AccountingConnection.organization_id == organization_id,
                AccountingConnection.provider == provider,
                AccountingConnection.status != ConnectionStatus.DISCONNECTED,
            )
        )
        return result.scalar_one_or_none()

    async def get(
        self, organization_id: uuid.UUID, connection_id: uuid.UUID
    ) -> AccountingConnection | None:
        result = await self._session.execute(
            select(AccountingConnection).where(
                AccountingConnection.organization_id == organization_id,
                AccountingConnection.id == connection_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_for_organization(
        self, organization_id: uuid.UUID
    ) -> Sequence[AccountingConnection]:
        result = await self._session.execute(
            select(AccountingConnection)
            .where(AccountingConnection.organization_id == organization_id)
            .order_by(AccountingConnection.created_at.desc())
        )
        return result.scalars().all()

    def add(self, connection: AccountingConnection) -> AccountingConnection:
        self._session.add(connection)
        return connection

    async def mark_disconnected(
        self, organization_id: uuid.UUID, connection: AccountingConnection
    ) -> None:
        if connection.organization_id != organization_id:
            raise ValueError("connection does not belong to the given organization")
        connection.status = ConnectionStatus.DISCONNECTED
        connection.disconnected_at = utc_now()


class SyncAccountingConnectionRepository:
    """The worker side (ARCHITECTURE 3.3)."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get(
        self, organization_id: uuid.UUID, connection_id: uuid.UUID
    ) -> AccountingConnection | None:
        return self._session.execute(
            select(AccountingConnection).where(
                AccountingConnection.organization_id == organization_id,
                AccountingConnection.id == connection_id,
            )
        ).scalar_one_or_none()

    # lint-org-scope: unscoped -- webhook realm resolution ANSWERS "which
    # organization?", so it cannot be scoped by one. The realm id arrives on a
    # signature-verified payload, and the caller scopes the session to whatever
    # organization this returns before touching any other table.
    def resolve_by_realm(
        self, provider: AccountingProviderName, external_company_id: str
    ) -> AccountingConnection | None:
        """Map a provider company id to a connection.

        Deliberately restricted to CONNECTED rows: a notification for a realm
        that has been disconnected is recorded IGNORED and answered 200, because
        returning an error would make the provider retry a notification we will
        never want.
        """
        return self._session.execute(
            select(AccountingConnection).where(
                AccountingConnection.provider == provider,
                AccountingConnection.external_company_id == external_company_id,
                AccountingConnection.status == ConnectionStatus.CONNECTED,
            )
        ).scalar_one_or_none()

    # lint-org-scope: unscoped -- the keep-alive sweep runs across every tenant
    # by design; it is a system job with no caller organization, and scoping it
    # to one would leave every other connection to die silently.
    def due_for_keepalive(self, before: object) -> Sequence[AccountingConnection]:
        """Connections whose access token is close enough to expiry to refresh.

        QuickBooks refresh tokens rotate on a ~24-26h cadence, so an idle
        connection can die on its own. This sweep is what stops that being
        discovered by a user (QB5).
        """
        return (
            self._session.execute(
                select(AccountingConnection).where(
                    AccountingConnection.status == ConnectionStatus.CONNECTED,
                    AccountingConnection.access_token_expires_at <= before,
                )
            )
            .scalars()
            .all()
        )

    # lint-org-scope: unscoped -- the reconciliation sweep runs across every
    # tenant by design; it is a system job with no caller organization, and
    # scoping it to one would leave every other ledger to drift silently.
    def due_for_reconciliation(self, before: object) -> Sequence[AccountingConnection]:
        """Connections that have not synced recently enough.

        The safety net beneath webhooks. Intuit's notifications are aggregated
        and best-effort: a delivery can be dropped, our endpoint can be briefly
        unreachable, and a signature failure is answered 401 by design. Any of
        those leaves the ledger silently stale until somebody clicks Sync --
        which is exactly what this product must not require.

        A connection that has never synced is included: its automatic first
        import may have been lost before it ran.
        """
        return (
            self._session.execute(
                select(AccountingConnection).where(
                    AccountingConnection.status == ConnectionStatus.CONNECTED,
                    or_(
                        AccountingConnection.last_synced_at.is_(None),
                        AccountingConnection.last_synced_at <= before,
                    ),
                )
            )
            .scalars()
            .all()
        )
