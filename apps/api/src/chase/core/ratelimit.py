"""Redis token bucket (API 4).

A token bucket rather than a fixed window, because a fixed window lets a caller
spend the whole quota in the last second of window N and the whole quota again in
the first second of window N+1 -- twice the intended rate, at exactly the moment a
limit is supposed to bite. The bucket refills continuously, so the average rate is
the limit and short bursts are still allowed up to capacity.

The check is a Lua script so read-modify-write is atomic on the server. Doing it
as ``GET`` then ``SET`` from Python means two concurrent workers both read the
last token and both spend it, which is precisely the case a rate limit exists for.

Login, signup, and password reset are absent from every scope below: those are
Clerk's endpoints and Clerk owns their abuse protection.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from chase.core.errors import RateLimitedError

if TYPE_CHECKING:
    from redis.asyncio import Redis

_TOKEN_BUCKET_LUA = """
local key       = KEYS[1]
local capacity  = tonumber(ARGV[1])
local rate      = tonumber(ARGV[2])
local now       = tonumber(ARGV[3])
local cost      = tonumber(ARGV[4])
local ttl       = tonumber(ARGV[5])

local state  = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts     = tonumber(state[2])

if tokens == nil then
  tokens = capacity
  ts = now
end

-- Refill for elapsed time, capped at capacity.
local elapsed = now - ts
if elapsed < 0 then elapsed = 0 end
tokens = math.min(capacity, tokens + elapsed * rate)

local allowed = 0
local retry_after = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_after = math.ceil((cost - tokens) / rate)
  if retry_after < 1 then retry_after = 1 end
end

redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, ttl)

return {allowed, retry_after}
"""


@dataclass(frozen=True, slots=True)
class Limit:
    """``capacity`` requests, refilling over ``per_seconds``."""

    capacity: int
    per_seconds: int

    @property
    def refill_per_second(self) -> float:
        return self.capacity / self.per_seconds

    @classmethod
    def per_minute(cls, capacity: int) -> Limit:
        return cls(capacity, 60)

    @classmethod
    def per_hour(cls, capacity: int) -> Limit:
        return cls(capacity, 3600)


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    retry_after_seconds: int


class RateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._script = redis.register_script(_TOKEN_BUCKET_LUA)

    async def consume(self, key: str, limit: Limit, *, cost: int = 1) -> Decision:
        # TTL is two full refill windows: long enough that a bucket is never
        # evicted mid-window (which would silently reset someone's quota), short
        # enough that idle keys expire instead of accumulating.
        ttl = limit.per_seconds * 2
        allowed, retry_after = await self._script(
            keys=[f"ratelimit:{key}"],
            args=[limit.capacity, limit.refill_per_second, time.time(), cost, ttl],
        )
        return Decision(allowed=bool(allowed), retry_after_seconds=int(retry_after))

    async def enforce(self, key: str, limit: Limit, *, cost: int = 1) -> None:
        """Consume a token or raise 429 with ``Retry-After`` (API 2)."""
        decision = await self.consume(key, limit, cost=cost)
        if not decision.allowed:
            raise RateLimitedError(decision.retry_after_seconds)
