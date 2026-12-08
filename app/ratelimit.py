"""Per-API-key rate limiting with a sliding window.

Two implementations with the same interface:

* RedisRateLimiter: the default under docker compose. The count lives in Redis, so every copy of
  the API shares it; you can run several API containers behind a load balancer and a partner still
  gets exactly 60 (or 600) requests per minute in total.
* InMemoryRateLimiter: used when REDIS_URL is not set (local runs, unit tests). Correct only for a
  single API process.

Both keep a log of request times for the last 60 seconds and allow a request only if fewer than
`limit` are in the log. This is exact (no burst at minute boundaries, unlike fixed windows).
"""
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass

log = logging.getLogger(__name__)

PLAN_LIMITS = {"starter": 60, "growth": 600}  # requests per minute
WINDOW_SECONDS = 60.0


@dataclass
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after: int  # seconds until a request would be allowed (0 if allowed now)


class InMemoryRateLimiter:
    def __init__(self, window_seconds: float = WINDOW_SECONDS, clock=time.monotonic):
        self.window = window_seconds
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}

    async def hit(self, key: str, limit: int) -> RateLimitResult:
        """Record one request for `key` if it is under `limit` in the last window.

        There is no await between reading and writing the log, so on one asyncio event loop
        two requests cannot interleave here: no lock is needed.
        """
        now = self.clock()
        hits = self._hits.setdefault(key, deque())
        while hits and hits[0] <= now - self.window:
            hits.popleft()

        if len(hits) >= limit:
            retry_after = max(1, int(hits[0] + self.window - now + 0.999))
            return RateLimitResult(False, limit, 0, retry_after)

        hits.append(now)
        return RateLimitResult(True, limit, limit - len(hits), 0)

    async def aclose(self) -> None:
        pass


# Runs atomically inside Redis, so two API copies can't both read "59" and both let a request in.
# Uses Redis's own clock (TIME) so API copies with slightly different clocks still agree.
# One sorted set per API key: member = unique request id, score = time in ms.
_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local member = ARGV[3]

local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window_ms)
local count = redis.call('ZCARD', key)
if count >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  return {0, count, tonumber(oldest[2]) + window_ms - now}
end
redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, window_ms)
return {1, count + 1, 0}
"""


class RedisRateLimiter:
    def __init__(self, redis_client, window_seconds: float = WINDOW_SECONDS, key_prefix: str = "ratelimit:"):
        self.redis = redis_client
        self.window_ms = int(window_seconds * 1000)
        self.key_prefix = key_prefix
        self._script = redis_client.register_script(_SLIDING_WINDOW_LUA)

    @classmethod
    def from_url(cls, url: str, **kwargs) -> "RedisRateLimiter":
        import redis.asyncio as redis

        # Connections are pooled and reused, so the connect timeout is only paid when a new one
        # is opened (e.g. a burst at startup) and can be generous. Each command must still be
        # quick, because the rate limit check is inside the 150 ms budget.
        client = redis.from_url(url, socket_timeout=0.1, socket_connect_timeout=1.0)
        return cls(client, **kwargs)

    async def hit(self, key: str, limit: int) -> RateLimitResult:
        try:
            allowed, count, retry_ms = await self._script(
                keys=[self.key_prefix + key], args=[limit, self.window_ms, uuid.uuid4().hex])
        except Exception as exc:  # redis.RedisError, timeouts, connection refused
            # Fail open: if Redis is down we keep scoring payments rather than reject every
            # partner. Trade-off: limits are not enforced until Redis is back (logged loudly).
            log.warning("rate limiter unavailable, allowing request: %s", exc)
            return RateLimitResult(True, limit, limit, 0)

        if not allowed:
            return RateLimitResult(False, limit, 0, max(1, -(-int(retry_ms) // 1000)))
        return RateLimitResult(True, limit, limit - int(count), 0)

    async def aclose(self) -> None:
        await self.redis.aclose()


def create_rate_limiter(redis_url: str | None):
    if redis_url:
        return RedisRateLimiter.from_url(redis_url)
    log.info("REDIS_URL not set: using the in-memory rate limiter (single process only)")
    return InMemoryRateLimiter()