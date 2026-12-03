"""Rate and concurrency limits shared by every gateway process through Redis.

Same interface and error codes as security.Limits. Each check runs as one Lua script
using Redis's own clock, so processes on different hosts agree on the window. A slot is
a lease that expires on its own, so a crashed process cannot hold slots forever. If
Redis cannot be reached the request is refused (fail closed), never let through.
"""

import uuid

from redis.asyncio import Redis
from redis.exceptions import RedisError

from pprouter.errors import GatewayError

WINDOW_MS = 60_000

# KEYS[1] rate zset. ARGV: window_ms, limit, member.
# Returns {1, 0} when admitted, {0, retry_after_seconds} when over the limit.
RATE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local window = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local wait = math.ceil((tonumber(oldest[2]) + window - now) / 1000)
  if wait < 1 then wait = 1 end
  return {0, wait}
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('PEXPIRE', KEYS[1], window)
return {1, 0}
"""

# KEYS[1] grant leases, KEYS[2] global leases. ARGV: lease_ms, grant_limit, global_limit, member.
# Scores are lease expiry times; expired leases are dropped before counting.
ACQUIRE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2])
   or redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[3]) then
  return 0
end
local expiry = now + tonumber(ARGV[1])
redis.call('ZADD', KEYS[1], expiry, ARGV[4])
redis.call('ZADD', KEYS[2], expiry, ARGV[4])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[1]))
redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[1]))
return 1
"""


def unavailable() -> GatewayError:
    return GatewayError(
        503, "limits_unavailable", "Admission control is unavailable; try again.", retry_after=5
    )


class RedisLimits:
    def __init__(self, url: str, maximum: int, lease_seconds: float, prefix: str = "pprouter"):
        self.redis = Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)
        self.maximum = maximum
        self.lease_ms = int(lease_seconds * 1000)
        self.prefix = prefix
        self._rate = self.redis.register_script(RATE)
        self._acquire = self.redis.register_script(ACQUIRE)

    def key(self, *parts: str) -> str:
        return ":".join((self.prefix, *parts))

    async def rate(self, key: str, limit: int):
        try:
            admitted, wait = await self._rate(
                keys=[self.key("rate", key)], args=[WINDOW_MS, limit, uuid.uuid4().hex]
            )
        except RedisError:
            raise unavailable() from None
        if not int(admitted):
            raise GatewayError(
                429, "rate_limit_exceeded", "Request rate limit exceeded.", retry_after=int(wait)
            )

    async def acquire(self, caller):
        grant = caller.grant.id
        await self.rate(f"grant:{grant}", caller.grant.rpm)
        member = uuid.uuid4().hex
        keys = [self.key("active", "grant", grant), self.key("active", "all")]
        try:
            admitted = await self._acquire(
                keys=keys, args=[self.lease_ms, caller.grant.concurrency, self.maximum, member]
            )
        except RedisError:
            raise unavailable() from None
        if not int(admitted):
            raise GatewayError(
                429, "concurrency_limit", "Concurrent request limit exceeded.", retry_after=1
            )
        released = False

        async def release():
            nonlocal released
            if released:
                return
            released = True
            try:
                async with self.redis.pipeline(transaction=True) as pipe:
                    await pipe.zrem(keys[0], member).zrem(keys[1], member).execute()
            except RedisError:
                # The lease expires on its own; nothing else to undo.
                pass

        return release

    async def active(self) -> int:
        return int(await self.redis.zcard(self.key("active", "all")))

    async def ping(self):
        try:
            await self.redis.ping()
        except RedisError as exc:
            raise RuntimeError(f"Redis is unreachable at startup: {exc}") from None

    async def close(self):
        await self.redis.aclose()
