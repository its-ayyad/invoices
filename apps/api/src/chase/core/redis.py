"""One constructor for the async Redis client.

Every call site goes through here so that connection defaults -- notably
``decode_responses`` -- are decided once. The JWKS cache stores JSON strings and
the rate limiter reads numbers back out of Lua results; having half the codebase
receive ``bytes`` and the other half ``str`` is a debugging afternoon nobody
needs.

The client version is pinned to 6.4.0, not 8.x, and that is deliberate: the
Redis *server* is 8.x, but ``celery[redis]`` pulls ``kombu[redis]``, whose
``redis<6.5`` pin makes anything newer unsatisfiable. redis-py 6.4 speaks to a
Redis 8 server without issue (ARCHITECTURE 3.4).
"""

from __future__ import annotations

from typing import Any

from redis.asyncio import Redis


def create_redis(url: str, *, decode_responses: bool = True, **kwargs: Any) -> Redis:
    """Build an async Redis client from a URL."""
    client: Redis = Redis.from_url(url, decode_responses=decode_responses, **kwargs)
    return client
