"""Clerk's JWKS, cached in Redis, fetched defensively (API 1.2).

Three properties this module exists to guarantee:

1. **A normal request makes no network call to Clerk.** The key set is cached in
   Redis and refreshed in the background by a beat task, so Clerk's latency is
   not on our hot path and a Clerk blip does not become a 401 storm.

2. **A JWKS fetch failure fails closed.** It raises, and the caller returns 401.
   There is no path in this file that returns a key it did not verify, and no
   fallback to unverified decoding. This is the single most dangerous "helpful"
   fallback available in a JWT implementation, so it is called out here.

3. **An unknown ``kid`` triggers at most one refetch per interval, process-wide.**
   Key rotation is real and must be handled without a deploy -- but a naive
   "unknown kid -> refetch" is a request amplifier: an attacker sends tokens with
   random ``kid`` values and we DDoS Clerk on their behalf, then fail our own
   requests when Clerk rate-limits us. The refetch is gated by a Redis ``SET NX EX``
   lock, which is what makes the amplification factor bounded rather than 1:1.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx
import jwt

from chase.core.errors import InvalidTokenError
from chase.core.logging import get_logger

if TYPE_CHECKING:
    from redis.asyncio import Redis

log = get_logger(__name__)

# Minimum seconds between two JWKS refetches triggered by an unknown kid.
# Clerk rotates keys rarely; ten seconds is far below any legitimate rotation
# cadence and far above what makes flooding useful.
REFETCH_MIN_INTERVAL_SECONDS = 10
FETCH_TIMEOUT_SECONDS = 5.0


class JwksUnavailableError(InvalidTokenError):
    """Raised when no verified key can be produced, for any reason.

    A subclass of ``InvalidTokenError`` so it surfaces as 401 rather than 503:
    from the caller's perspective we could not verify their token, and telling
    an unauthenticated client about our upstream's health is not useful to them
    and mildly useful to an attacker.
    """

    message = "Your session could not be verified. Please sign in again."


class JwksCache:
    def __init__(
        self,
        *,
        redis: Redis,
        jwks_url: str,
        cache_seconds: int,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._redis = redis
        self._url = jwks_url
        self._cache_seconds = cache_seconds
        self._client = client
        self._cache_key = f"jwks:{jwks_url}"
        self._refetch_lock_key = f"jwks:refetch:{jwks_url}"

    async def get_signing_key(self, kid: str) -> jwt.PyJWK:
        """Return the verified signing key for ``kid``, or raise.

        Never returns ``None`` and never returns an unverified key.
        """
        cached = await self._read_cache()
        if cached is not None:
            key = _find_key(cached, kid)
            if key is not None:
                return key

        # Either nothing is cached, or the cached set predates a rotation.
        if not await self._may_refetch():
            log.warning(
                "jwks.refetch_suppressed",
                kid=kid,
                reason="rate_limited",
                had_cache=cached is not None,
            )
            raise JwksUnavailableError

        fetched = await self._fetch_and_cache()
        key = _find_key(fetched, kid)
        if key is None:
            log.warning("jwks.unknown_kid", kid=kid)
            raise JwksUnavailableError
        return key

    async def refresh(self) -> int:
        """Force a refresh. Called by the beat task; returns the key count."""
        data = await self._fetch_and_cache()
        return len(data.get("keys", []))

    # -- internals ---------------------------------------------------------

    async def _read_cache(self) -> dict[str, Any] | None:
        raw = await self._redis.get(self._cache_key)
        if raw is None:
            return None
        try:
            parsed: dict[str, Any] = json.loads(raw)
            return parsed
        except (ValueError, TypeError):
            # Corrupt cache entry: drop it and let the caller refetch rather
            # than failing every request until the TTL expires.
            await self._redis.delete(self._cache_key)
            return None

    async def _may_refetch(self) -> bool:
        acquired = await self._redis.set(
            self._refetch_lock_key, "1", nx=True, ex=REFETCH_MIN_INTERVAL_SECONDS
        )
        return bool(acquired)

    async def _fetch_and_cache(self) -> dict[str, Any]:
        client = self._client
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=FETCH_TIMEOUT_SECONDS)
        try:
            response = await client.get(self._url)
            response.raise_for_status()
            data: dict[str, Any] = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            # Fail closed. Do not serve a stale-but-present cache here either:
            # we only reach this path when the cache could not answer.
            log.error("jwks.fetch_failed", url=self._url, error=str(exc))
            raise JwksUnavailableError from exc
        finally:
            if owns_client:
                await client.aclose()

        if not isinstance(data.get("keys"), list) or not data["keys"]:
            log.error("jwks.malformed", url=self._url)
            raise JwksUnavailableError

        await self._redis.set(self._cache_key, json.dumps(data), ex=self._cache_seconds)
        log.info("jwks.refreshed", url=self._url, keys=len(data["keys"]))
        return data


def _find_key(jwks: dict[str, Any], kid: str) -> jwt.PyJWK | None:
    for entry in jwks.get("keys", []):
        if isinstance(entry, dict) and entry.get("kid") == kid:
            try:
                return jwt.PyJWK.from_dict(entry)
            except jwt.PyJWKError:
                log.error("jwks.unusable_key", kid=kid)
                return None
    return None
