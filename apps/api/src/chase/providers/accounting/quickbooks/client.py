"""The QuickBooks Online adapter: OAuth, HTTP, pagination, throttling.

Verified against Intuit's OIDC discovery document and current API guides on
2026-08-27. Every endpoint and limit below carries the constraint that decided
it, because all of them are the provider's to change.

Deliberately **not** built on `intuit-oauth` or `python-quickbooks`: the
security-critical surface here is token handling and webhook verification, and
the Phase 2 exit criteria demand negative-case tests over code we own -- the same
reasoning that led Phase 1 to verify Clerk JWTs itself.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import timedelta
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlencode

import httpx

from chase.core.clock import utc_now
from chase.core.logging import get_logger
from chase.models.enums import AccountingProviderName
from chase.providers.accounting.base import (
    ChangeNotification,
    CompanyInfo,
    ConnCtx,
    Page,
    ProviderAuthError,
    ProviderRateLimitedError,
    ProviderTokens,
    ProviderUnavailableError,
    RawCustomer,
    RawInvoice,
    RawPayment,
    SyncCursor,
)
from chase.providers.accounting.quickbooks import mapper

if TYPE_CHECKING:
    from chase.config import Settings

log = get_logger(__name__)

# Verified 2026-08-27 from Intuit's OIDC discovery documents. Identical for
# sandbox and production -- only the API base URL and credentials differ.
AUTHORIZE_URL = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
REVOKE_URL = "https://developer.api.intuit.com/v2/oauth2/tokens/revoke"

API_BASE = {
    "sandbox": "https://sandbox-quickbooks.api.intuit.com",
    "production": "https://quickbooks.api.intuit.com",
}

SCOPE = "com.intuit.quickbooks.accounting"

# Query pagination cap. Asking for more is silently truncated.
MAX_RESULTS = 1000

# Refresh this far before nominal expiry. Covers clock skew between us and
# Intuit plus the duration of an in-flight request.
EXPIRY_SKEW = timedelta(minutes=5)

HTTP_TIMEOUT = 30.0


class QuickBooksProvider:
    """Implements `AccountingProvider` for QuickBooks Online."""

    name: ClassVar[AccountingProviderName] = AccountingProviderName.QUICKBOOKS

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._client = client
        self._client_id = settings.quickbooks_client_id
        self._client_secret = settings.quickbooks_client_secret.get_secret_value()
        self._redirect_uri = settings.quickbooks_redirect_uri
        self._minor_version = settings.quickbooks_minor_version
        self._api_base = API_BASE[settings.quickbooks_environment]

    # -- HTTP plumbing -----------------------------------------------------

    def _basic_auth(self) -> str:
        raw = f"{self._client_id}:{self._client_secret}".encode()
        return base64.b64encode(raw).decode()

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One place where every provider HTTP failure is classified.

        Mapping transport and status codes to typed errors here means the sync
        layer decides policy (retry? PARTIAL? mark the connection dead?) without
        ever inspecting an `httpx.Response` -- which would leak provider
        specifics upward.
        """
        client = self._client
        owns = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=HTTP_TIMEOUT)
        try:
            response = await client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            log.warning("quickbooks.transport_error", url=url, error=str(exc))
            raise ProviderUnavailableError(str(exc)) from exc
        finally:
            if owns:
                await client.aclose()

        if response.status_code in (401, 403):
            raise ProviderAuthError(f"provider returned {response.status_code}")
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            delay = int(retry_after) if retry_after and retry_after.isdigit() else None
            raise ProviderRateLimitedError(delay)
        if response.status_code >= 500:
            raise ProviderUnavailableError(f"provider returned {response.status_code}")
        return response

    # -- OAuth -------------------------------------------------------------

    def authorization_url(self, state: str, code_challenge: str) -> str:
        """Build the consent URL.

        PKCE parameters are sent even though Intuit does not advertise support
        (`code_challenge_methods_supported` is absent from discovery). They cost
        nothing and position us if Intuit adopts it -- but they are **not** a
        security control here. The controls are the Redis-bound single-use
        `state` and client authentication (QB1).
        """
        params = {
            "client_id": self._client_id,
            "response_type": "code",
            "scope": SCOPE,
            "redirect_uri": self._redirect_uri,
            "state": state,
        }
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        return f"{AUTHORIZE_URL}?{urlencode(params)}"

    def _tokens_from_response(self, data: dict[str, Any]) -> ProviderTokens:
        now = utc_now()
        access_expires = now + timedelta(seconds=int(data.get("expires_in", 3600)))

        refresh_expires = None
        if (seconds := data.get("x_refresh_token_expires_in")) is not None:
            try:
                refresh_expires = now + timedelta(seconds=int(seconds))
            except (TypeError, ValueError):
                refresh_expires = None

        refresh = data.get("refresh_token")
        if not refresh:
            # QuickBooks refresh tokens ROTATE: every refresh response carries a
            # new one, and the previous is invalidated. A response without one is
            # not something to paper over -- persisting nothing would leave the
            # connection holding a token Intuit has already retired.
            raise ProviderAuthError("token response carried no refresh_token")

        return ProviderTokens(
            access_token=str(data["access_token"]),
            refresh_token=str(refresh),
            access_token_expires_at=access_expires,
            refresh_token_expires_at=refresh_expires,
            scopes=tuple(str(data.get("scope", SCOPE)).split()),
        )

    async def exchange_code(self, code: str, realm_id: str) -> ProviderTokens:
        response = await self._request(
            "POST",
            TOKEN_URL,
            headers={
                "Authorization": f"Basic {self._basic_auth()}",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._redirect_uri,
            },
        )
        if response.status_code >= 400:
            log.warning("quickbooks.code_exchange_failed", status=response.status_code)
            raise ProviderAuthError(f"code exchange failed ({response.status_code})")
        return self._tokens_from_response(response.json())

    async def refresh_tokens(self, refresh_token: str) -> ProviderTokens:
        response = await self._request(
            "POST",
            TOKEN_URL,
            headers={
                "Authorization": f"Basic {self._basic_auth()}",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        )
        if response.status_code >= 400:
            log.warning("quickbooks.refresh_failed", status=response.status_code)
            raise ProviderAuthError(f"refresh failed ({response.status_code})")
        return self._tokens_from_response(response.json())

    async def revoke(self, refresh_token: str) -> None:
        """Best-effort upstream revocation on disconnect.

        A failure here is logged and swallowed: the user asked to disconnect, and
        refusing to do so locally because Intuit was unreachable would leave them
        stuck with a connection they explicitly rejected. Local state is the one
        that governs whether we ever call the provider again.
        """
        try:
            response = await self._request(
                "POST",
                REVOKE_URL,
                headers={
                    "Authorization": f"Basic {self._basic_auth()}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json={"token": refresh_token},
            )
            if response.status_code >= 400:
                log.warning("quickbooks.revoke_failed", status=response.status_code)
        except Exception as exc:  # disconnect must not be blockable
            log.warning("quickbooks.revoke_error", error=type(exc).__name__)

    # -- Reads -------------------------------------------------------------

    def _api_url(self, ctx: ConnCtx, path: str) -> str:
        return f"{self._api_base}/v3/company/{ctx.external_company_id}/{path}"

    async def _query(self, ctx: ConnCtx, statement: str) -> dict[str, Any]:
        """Run one SQL-like Query request.

        `minorversion` is always sent: omitting it falls back to the 2014 schema,
        which silently drops fields rather than erroring — the dangerous kind of
        breakage (QB9).
        """
        response = await self._request(
            "GET",
            self._api_url(ctx, "query"),
            params={"query": statement, "minorversion": self._minor_version},
            headers={
                "Authorization": f"Bearer {ctx.access_token}",
                "Accept": "application/json",
            },
        )
        if response.status_code >= 400:
            log.warning("quickbooks.query_failed", status=response.status_code)
            raise ProviderUnavailableError(f"query failed ({response.status_code})")
        payload: dict[str, Any] = response.json()
        return payload.get("QueryResponse") or {}

    @staticmethod
    def _select(entity: str, cursor: SyncCursor) -> str:
        """Build the paged SELECT.

        Ordered by `MetaData.LastUpdatedTime` deliberately: offset pagination
        over a ledger that is being edited underneath us will skip and duplicate
        rows unless the ordering is stable and monotonic in the same field the
        incremental watermark uses.
        """
        where = ""
        if cursor.changed_since is not None:
            stamp = cursor.changed_since.isoformat()
            where = f" WHERE MetaData.LastUpdatedTime > '{stamp}'"
        return (
            f"SELECT * FROM {entity}{where} "
            f"ORDER BY MetaData.LastUpdatedTime "
            f"STARTPOSITION {cursor.position} MAXRESULTS {MAX_RESULTS}"
        )

    @staticmethod
    def _next_cursor(cursor: SyncCursor, received: int) -> SyncCursor | None:
        """`None` exactly when the provider has no more data.

        A short page means the end; a full page means ask again from the next
        offset. Inferring completion from an empty page alone would stop early
        on providers that return a short page mid-stream.
        """
        if received < MAX_RESULTS:
            return None
        return SyncCursor(
            position=cursor.position + received,
            changed_since=cursor.changed_since,
            extra=cursor.extra,
        )

    async def fetch_company(self, ctx: ConnCtx) -> CompanyInfo:
        result = await self._query(ctx, "SELECT * FROM CompanyInfo")
        rows = result.get("CompanyInfo") or []
        return mapper.map_company(rows[0] if rows else {}, ctx.external_company_id)

    async def fetch_customers(self, ctx: ConnCtx, cursor: SyncCursor) -> Page[RawCustomer]:
        result = await self._query(ctx, self._select("Customer", cursor))
        rows = result.get("Customer") or []
        return Page(
            items=tuple(mapper.map_customer(row) for row in rows),
            next_cursor=self._next_cursor(cursor, len(rows)),
        )

    async def fetch_invoices(self, ctx: ConnCtx, cursor: SyncCursor) -> Page[RawInvoice]:
        result = await self._query(ctx, self._select("Invoice", cursor))
        rows = result.get("Invoice") or []
        items: list[RawInvoice] = []
        for row in rows:
            try:
                items.append(mapper.map_invoice(row))
            except ValueError as exc:
                # One malformed invoice must not abort a 5,000-invoice import.
                log.warning("quickbooks.invoice_skipped", reason=str(exc))
        return Page(items=tuple(items), next_cursor=self._next_cursor(cursor, len(rows)))

    async def fetch_payments(self, ctx: ConnCtx, cursor: SyncCursor) -> Page[RawPayment]:
        result = await self._query(ctx, self._select("Payment", cursor))
        rows = result.get("Payment") or []
        items: list[RawPayment] = []
        for row in rows:
            try:
                items.extend(mapper.map_payments(row))
            except ValueError as exc:
                log.warning("quickbooks.payment_skipped", reason=str(exc))
        # Paging counts PROVIDER rows, not the allocations we expanded them into.
        return Page(items=tuple(items), next_cursor=self._next_cursor(cursor, len(rows)))

    # -- Webhooks ----------------------------------------------------------

    def verify_webhook(self, body: bytes, headers: dict[str, str]) -> bool:
        """HMAC-SHA256 over the RAW body; the header is base64 (verified 2026-08-27).

        Header lookup is case-insensitive because HTTP header casing is not
        guaranteed and Starlette normalises differently from what Intuit sends.

        Fails closed when the verifier token is unset: an unconfigured secret
        must never mean "accept anything".
        """
        token = self._settings.quickbooks_webhook_verifier_token.get_secret_value()
        if not token:
            log.error("quickbooks.webhook.no_verifier_configured")
            return False

        lowered = {k.lower(): v for k, v in headers.items()}
        signature = lowered.get("intuit-signature")
        if not signature:
            return False

        expected = hmac.new(token.encode(), body, hashlib.sha256).digest()
        try:
            provided = base64.b64decode(signature, validate=True)
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(expected, provided)

    def parse_webhook(self, body: bytes) -> list[ChangeNotification]:
        """Parse a verified CloudEvents payload.

        **Never call this before `verify_webhook`.** The order matters: parsing
        first would mean acting on bytes whose origin is unproven.

        Accepts an object or an array -- one delivery may carry events for
        several companies (QB10).
        """
        try:
            payload = json.loads(body)
        except ValueError:
            log.warning("quickbooks.webhook.malformed_json")
            return []
        return mapper.parse_cloudevents_webhook(payload)
