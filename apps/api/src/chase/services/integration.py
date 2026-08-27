"""``IntegrationService`` -- connecting and disconnecting an accounting ledger.

Owns the OAuth dance and the connection row. Deliberately knows nothing about
QuickBooks: it resolves an adapter through the registry and speaks only the
canonical protocol, so a Xero adapter would need no change here
(ARCHITECTURE §11, enforced by ``tools/lint_provider_imports.py``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from chase.core.clock import utc_now
from chase.core.crypto import decrypt_token, encrypt_token, token_aad
from chase.core.errors import BadRequestError, ConflictError, ErrorCode, NotFoundError
from chase.core.logging import get_logger
from chase.models.accounting_connection import AccountingConnection
from chase.models.enums import AccountingProviderName, ConnectionStatus
from chase.providers.accounting.base import ConnCtx, ProviderAuthError, ProviderTokens
from chase.providers.accounting.registry import get_accounting_provider

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from chase.config import Settings
    from chase.core.context import ActorContext
    from chase.repositories.accounting_connections import AccountingConnectionRepository
    from chase.services.audit import AuditService

log = get_logger(__name__)

#: How long a user has to complete consent at Intuit. Ten minutes is generous
#: for a human and short enough that a leaked state value is worthless by the
#: time anyone could use it.
STATE_TTL_SECONDS = 600

STATE_KEY_PREFIX = "qbo:oauth:state:"


@dataclass(frozen=True, slots=True)
class PendingAuthorization:
    authorization_url: str
    state: str


@dataclass(frozen=True, slots=True)
class OAuthState:
    organization_id: uuid.UUID
    user_id: uuid.UUID
    code_verifier: str


class IntegrationService:
    def __init__(
        self,
        *,
        session: AsyncSession,
        redis: Redis,
        connections: AccountingConnectionRepository,
        audit: AuditService,
        settings: Settings,
    ) -> None:
        self._session = session
        self._redis = redis
        self._connections = connections
        self._audit = audit
        self._settings = settings

    # -- Connect -----------------------------------------------------------

    async def begin_authorization(
        self, actor: ActorContext, provider: AccountingProviderName
    ) -> PendingAuthorization:
        """Mint a bound, single-use ``state`` and return the consent URL.

        The Redis binding is the **entire CSRF defence**, and its absence is not
        a small bug. Without it the callback is a confused deputy: an attacker
        completes their own Intuit consent, then induces a victim's authenticated
        browser to hit our callback carrying the attacker's ``code`` and
        ``realmId`` -- binding the attacker's QuickBooks company into the
        victim's organization, or the victim's ledger into an organization the
        attacker controls.
        """
        organization_id = actor.require_organization_id
        user_id = actor.require_user_id

        existing = await self._connections.get_live(organization_id, provider)
        if existing is not None and existing.status is ConnectionStatus.CONNECTED:
            raise ConflictError(
                "This organization is already connected to QuickBooks.",
                code=ErrorCode.CONFLICT,
            )

        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )

        await self._redis.set(
            f"{STATE_KEY_PREFIX}{state}",
            json.dumps(
                {
                    "organization_id": str(organization_id),
                    "user_id": str(user_id),
                    "code_verifier": code_verifier,
                }
            ),
            ex=STATE_TTL_SECONDS,
        )

        adapter = get_accounting_provider(provider, self._settings)
        url = adapter.authorization_url(state, challenge)

        self._audit.record(
            actor,
            action="integration.authorization_started",
            entity_type="accounting_connection",
            metadata={"provider": provider.value},
        )
        return PendingAuthorization(authorization_url=url, state=state)

    async def consume_state(self, state: str) -> OAuthState:
        """Read and destroy the state in one atomic step.

        ``GETDEL`` rather than ``GET`` then ``DELETE``: the gap between two
        commands is exactly the window an attacker races to replay a callback.
        """
        raw = await self._redis.getdel(f"{STATE_KEY_PREFIX}{state}")
        if raw is None:
            log.warning("integration.oauth_state_rejected", reason="unknown_or_replayed")
            raise BadRequestError("That authorization link has expired. Please try again.")

        try:
            data = json.loads(raw)
            return OAuthState(
                organization_id=uuid.UUID(data["organization_id"]),
                user_id=uuid.UUID(data["user_id"]),
                code_verifier=str(data["code_verifier"]),
            )
        except (ValueError, KeyError, TypeError) as exc:
            log.error("integration.oauth_state_corrupt")
            raise BadRequestError("That authorization link is not valid.") from exc

    async def complete_authorization(
        self,
        actor: ActorContext,
        *,
        provider: AccountingProviderName,
        code: str,
        realm_id: str,
    ) -> AccountingConnection:
        """Exchange the code, bind the realm, and persist encrypted tokens."""
        organization_id = actor.require_organization_id

        adapter = get_accounting_provider(provider, self._settings)
        try:
            tokens = await adapter.exchange_code(code, realm_id)
        except ProviderAuthError as exc:
            log.warning("integration.code_exchange_failed", provider=provider.value)
            raise BadRequestError(
                "QuickBooks rejected the authorization. Please try connecting again."
            ) from exc

        existing = await self._connections.get_live(organization_id, provider)
        connection = existing or AccountingConnection(
            organization_id=organization_id,
            provider=provider,
            external_company_id=realm_id,
            access_token_ciphertext=b"",
            refresh_token_ciphertext=b"",
            access_token_expires_at=tokens.access_token_expires_at,
        )
        if existing is None:
            self._connections.add(connection)
            # Flush to obtain the id: the AAD binds ciphertext to this specific
            # connection, so it cannot be computed before the row exists.
            await self._session.flush()

        connection.external_company_id = realm_id
        self._apply_tokens(connection, tokens)
        connection.status = ConnectionStatus.CONNECTED
        connection.last_error = None
        connection.disconnected_at = None
        connection.connected_at = utc_now()
        connection.scopes = list(tokens.scopes)

        self._audit.record(
            actor,
            action="integration.connected",
            entity_type="accounting_connection",
            entity_id=connection.id,
            metadata={"provider": provider.value, "external_company_id": realm_id},
        )

        await self._session.flush()
        log.info(
            "integration.connected",
            provider=provider.value,
            organization_id=str(organization_id),
        )
        return connection

    # -- Tokens ------------------------------------------------------------

    def _apply_tokens(self, connection: AccountingConnection, tokens: ProviderTokens) -> None:
        """Encrypt and store BOTH tokens plus expiries, together.

        Both, always. QuickBooks refresh tokens rotate: a refresh returns a new
        one and invalidates the old. Persisting the access token without the
        refresh token would leave the connection holding a credential Intuit has
        already retired -- dead on the next refresh, with no way back except a
        user reconnecting.
        """
        key = self._settings.encryption_key_bytes()
        aad = token_aad(connection.organization_id, connection.provider.value, connection.id)

        connection.access_token_ciphertext = encrypt_token(tokens.access_token, key, aad)
        connection.refresh_token_ciphertext = encrypt_token(tokens.refresh_token, key, aad)
        connection.access_token_expires_at = tokens.access_token_expires_at
        connection.refresh_token_expires_at = tokens.refresh_token_expires_at
        connection.key_version = 1

    def read_access_token(self, connection: AccountingConnection) -> str:
        key = self._settings.encryption_key_bytes()
        aad = token_aad(connection.organization_id, connection.provider.value, connection.id)
        return decrypt_token(connection.access_token_ciphertext, key, aad)

    def read_refresh_token(self, connection: AccountingConnection) -> str:
        key = self._settings.encryption_key_bytes()
        aad = token_aad(connection.organization_id, connection.provider.value, connection.id)
        return decrypt_token(connection.refresh_token_ciphertext, key, aad)

    def connection_context(self, connection: AccountingConnection) -> ConnCtx:
        return ConnCtx(
            organization_id=connection.organization_id,
            connection_id=connection.id,
            external_company_id=connection.external_company_id,
            access_token=self.read_access_token(connection),
        )

    # -- Disconnect --------------------------------------------------------

    async def disconnect(
        self, actor: ActorContext, provider: AccountingProviderName
    ) -> AccountingConnection:
        """Revoke upstream, then mark the local row disconnected.

        Upstream revocation is best-effort. If Intuit is unreachable we still
        disconnect locally: the user asked to, and refusing because a third party
        was down would leave them stuck with a connection they rejected. Local
        status is what governs whether we ever call the provider again.
        """
        organization_id = actor.require_organization_id
        connection = await self._connections.get_live(organization_id, provider)
        if connection is None:
            raise NotFoundError("No QuickBooks connection to disconnect.")

        adapter = get_accounting_provider(provider, self._settings)
        try:
            await adapter.revoke(self.read_refresh_token(connection))
        except Exception as exc:  # disconnect must not be blockable
            log.warning("integration.revoke_failed", error=type(exc).__name__)

        await self._connections.mark_disconnected(organization_id, connection)

        self._audit.record(
            actor,
            action="integration.disconnected",
            entity_type="accounting_connection",
            entity_id=connection.id,
            metadata={"provider": provider.value},
        )
        await self._session.flush()
        log.info("integration.disconnected", provider=provider.value)
        return connection
