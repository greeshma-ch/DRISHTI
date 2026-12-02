"""Shared state backend abstraction with RedisBackend and MemoryBackend.

When REDIS_URL is empty, MemoryBackend is used (single-worker behavior).
When REDIS_URL is configured, RedisBackend uses 80 ms connect/read timeouts
with no retries on the hot path. On any Redis error or timeout, it logs at most
once per 30 s, enters a 5 s unhealthy backoff window, and falls back to
MemoryBackend so a dead Redis adds no latency.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
import weakref
from collections.abc import Callable
from typing import Any, Protocol

import redis
import redis.asyncio as aioredis

from .config import settings

logger = logging.getLogger(__name__)

REDIS_CONNECT_TIMEOUT_SEC = 0.08
REDIS_READ_TIMEOUT_SEC = 0.08
REDIS_ERROR_LOG_INTERVAL_SEC = 30.0
REDIS_UNHEALTHY_BACKOFF_SEC = 5.0

RATE_LIMIT_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local requested = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local dry_run = tonumber(ARGV[5])

local t = redis.call('TIME')
local now = tonumber(t[1]) + (tonumber(t[2]) / 1000000.0)

local vals = redis.call('HMGET', key, 'tokens', 'last_refill')
local tokens = tonumber(vals[1])
local last_refill = tonumber(vals[2])

if tokens == nil or last_refill == nil then
    tokens = burst
    last_refill = now
else
    local elapsed = math.max(0.0, now - last_refill)
    tokens = math.min(burst, tokens + elapsed * rate)
end

if tokens >= requested then
    if dry_run == 0 then
        tokens = tokens - requested
        redis.call('HSET', key, 'tokens', tostring(tokens), 'last_refill', tostring(now))
        redis.call('EXPIRE', key, ttl)
    end
    return {1, 0}
else
    local retry_after = math.floor((requested - tokens) / rate) + 1
    return {0, retry_after}
end
"""

EMERGENCY_WINDOW_LUA = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local window_sec = tonumber(ARGV[2])

local t = redis.call('TIME')
local now = tonumber(t[1]) + (tonumber(t[2]) / 1000000.0)
local cutoff = now - window_sec

redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local count = redis.call('ZCARD', key)
if count >= limit then
    return 0
end
local member = tostring(now) .. ':' .. tostring(t[2]) .. ':' .. tostring(count)
redis.call('ZADD', key, now, member)
redis.call('EXPIRE', key, window_sec)
return 1
"""


class StateBackend(Protocol):
    """Interface for shared server state (rate limits, circuit breaker, spend)."""

    @property
    def is_redis(self) -> bool: ...

    async def rate_limit_consume(
        self,
        key: str,
        rate: float,
        burst: int,
        tokens_to_consume: int,
        dry_run: bool = False,
    ) -> tuple[bool, int] | None: ...

    async def cb_before_call(
        self, threshold: int, open_duration: float, now_fn: Callable[[], float]
    ) -> tuple[str, bool]: ...

    async def cb_record_success(self, was_half_open: bool) -> None: ...

    async def cb_record_failure(
        self,
        was_half_open: bool,
        threshold: int,
        open_duration: float,
        now_fn: Callable[[], float],
    ) -> tuple[int, bool]: ...

    async def cb_get_state(self, threshold: int, open_duration: float, timeout: float) -> dict[str, Any]: ...

    def cb_get_state_sync(self, threshold: int, open_duration: float, timeout: float) -> dict[str, Any]: ...

    def cb_reset(self) -> None: ...

    def spend_seed(self, file_total: float) -> float: ...

    def spend_get(self, reseed_fn: Callable[[], float], fallback_total: float) -> float: ...

    def spend_incr(self, delta: float, reseed_fn: Callable[[], float], fallback_total: float) -> float: ...

    def emergency_allow(self, user_id: str, limit: int, window_sec: int) -> bool | None: ...


class MemoryBackend:
    """In-process fallback state backend (single-worker behavior)."""

    def __init__(self) -> None:
        self._cb_state: str = "closed"
        self._cb_failures: int = 0
        self._cb_last_failure_time: float = 0.0
        self._cb_lock: asyncio.Lock | None = None

    @property
    def is_redis(self) -> bool:
        return False

    def _get_cb_lock(self) -> asyncio.Lock:
        if self._cb_lock is None:
            self._cb_lock = asyncio.Lock()
        return self._cb_lock

    async def rate_limit_consume(
        self,
        key: str,
        rate: float,
        burst: int,
        tokens_to_consume: int,
        dry_run: bool = False,
    ) -> tuple[bool, int] | None:
        # MemoryBackend delegates to RateLimiter's existing SQLite implementation
        return None

    async def cb_before_call(
        self, threshold: int, open_duration: float, now_fn: Callable[[], float]
    ) -> tuple[str, bool]:
        """Check circuit state before call. Returns (state, permitted_to_call)."""
        async with self._get_cb_lock():
            now = now_fn()
            if self._cb_state == "open":
                if now - self._cb_last_failure_time >= open_duration:
                    self._cb_state = "half-open"
                    logger.info("Circuit breaker: transitioning to half-open")
                    return "half-open", True
                return "open", False
            return self._cb_state, True

    async def cb_record_success(self, was_half_open: bool) -> None:
        async with self._get_cb_lock():
            if self._cb_state == "half-open" or was_half_open:
                self._cb_state = "closed"
                self._cb_failures = 0
                logger.info("Circuit breaker: closed after successful half-open call")
            elif self._cb_state == "closed":
                self._cb_failures = 0

    async def cb_record_failure(
        self,
        was_half_open: bool,
        threshold: int,
        open_duration: float,
        now_fn: Callable[[], float],
    ) -> tuple[int, bool]:
        """Record failure. Returns (new_failure_count, opened_now)."""
        async with self._get_cb_lock():
            self._cb_failures += 1
            self._cb_last_failure_time = now_fn()
            if was_half_open or self._cb_failures >= threshold:
                self._cb_state = "open"
                return self._cb_failures, True
            return self._cb_failures, False

    async def cb_get_state(self, threshold: int, open_duration: float, timeout: float) -> dict[str, Any]:
        return self.cb_get_state_sync(threshold, open_duration, timeout)

    def cb_get_state_sync(self, threshold: int, open_duration: float, timeout: float) -> dict[str, Any]:
        return {
            "state": self._cb_state,
            "failure_count": self._cb_failures,
            "threshold": threshold,
            "open_duration_sec": open_duration,
            "timeout_sec": timeout,
        }

    def cb_reset(self) -> None:
        self._cb_state = "closed"
        self._cb_failures = 0
        self._cb_last_failure_time = 0.0
        self._cb_lock = None

    def spend_seed(self, file_total: float) -> float:
        return round(file_total, 6)

    def spend_get(self, reseed_fn: Callable[[], float], fallback_total: float) -> float:
        return round(fallback_total, 6)

    def spend_incr(self, delta: float, reseed_fn: Callable[[], float], fallback_total: float) -> float:
        return round(fallback_total + delta, 6)

    def emergency_allow(self, user_id: str, limit: int, window_sec: int) -> bool | None:
        return None


class RedisBackend:
    """Redis-backed shared state with 80 ms timeouts, 5 s unhealthy backoff, and MemoryBackend fallback."""

    CB_FAILURES_KEY = "cb:failures"
    CB_OPEN_KEY = "cb:open"
    CB_HALF_OPEN_LOCK_KEY = "cb:half_open_lock"
    CB_HALF_OPEN_LOCK_TTL = 10
    SPEND_KEY = "spend:total_usd"

    def __init__(
        self,
        redis_url: str,
        async_client: aioredis.Redis | None = None,
        sync_client: redis.Redis | None = None,
        fallback: MemoryBackend | None = None,
        timeout_sec: float | None = None,
    ) -> None:
        self.redis_url = redis_url
        self._timeout_sec = (
            timeout_sec
            if timeout_sec is not None
            else (settings.REDIS_TIMEOUT_MS / 1000.0)
        )
        self._fallback = fallback or MemoryBackend()
        self._injected_async_client = async_client is not None
        self._async_client = async_client
        self._loop_clients: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, tuple[aioredis.Redis, Any]
        ] = weakref.WeakKeyDictionary()
        self._sync_client = sync_client or redis.Redis.from_url(
            redis_url,
            socket_connect_timeout=self._timeout_sec,
            socket_timeout=self._timeout_sec,
            retry_on_timeout=False,
            decode_responses=True,
        )
        self._unhealthy_until: float = 0.0
        self._last_error_log_at: float = 0.0
        self._injected_rate_limit_script = (
            async_client.register_script(RATE_LIMIT_LUA) if async_client is not None else None
        )
        self._emergency_script = self._sync_client.register_script(EMERGENCY_WINDOW_LUA)

    def _get_async(self) -> tuple[aioredis.Redis, Any]:
        """Return (async_client, rate_limit_script) bound to the active event loop."""
        if self._injected_async_client:
            assert self._async_client is not None
            return self._async_client, self._injected_rate_limit_script
        loop = asyncio.get_running_loop()
        cached = self._loop_clients.get(loop)
        if cached is None:
            client = aioredis.Redis.from_url(
                self.redis_url,
                socket_connect_timeout=self._timeout_sec,
                socket_timeout=self._timeout_sec,
                retry_on_timeout=False,
                decode_responses=True,
            )
            script = client.register_script(RATE_LIMIT_LUA)
            cached = (client, script)
            self._loop_clients[loop] = cached
        return cached

    @property
    def is_redis(self) -> bool:
        return True

    def _is_healthy(self) -> bool:
        return time.monotonic() >= self._unhealthy_until

    def _mark_unhealthy(self, op: str, exc: Exception) -> None:
        now = time.monotonic()
        self._unhealthy_until = now + REDIS_UNHEALTHY_BACKOFF_SEC
        if now - self._last_error_log_at >= REDIS_ERROR_LOG_INTERVAL_SEC:
            self._last_error_log_at = now
            logger.warning(
                "Redis unavailable during %s (%s: %s); backing off for %.0fs and using MemoryBackend",
                op,
                type(exc).__name__,
                exc,
                REDIS_UNHEALTHY_BACKOFF_SEC,
            )

    def reset_health(self) -> None:
        """Clear unhealthy backoff state (for testing)."""
        self._unhealthy_until = 0.0
        self._last_error_log_at = 0.0

    async def rate_limit_consume(
        self,
        key: str,
        rate: float,
        burst: int,
        tokens_to_consume: int,
        dry_run: bool = False,
    ) -> tuple[bool, int] | None:
        if not self._is_healthy():
            return None
        ttl = max(60, math.ceil(burst / max(rate, 1e-6)) * 2)
        try:
            _, script = self._get_async()
            res = await script(
                keys=[key],
                args=[rate, burst, tokens_to_consume, ttl, 1 if dry_run else 0],
            )
            return bool(int(res[0])), int(res[1])
        except Exception as exc:
            self._mark_unhealthy("rate_limit_consume", exc)
            return None

    async def cb_before_call(
        self, threshold: int, open_duration: float, now_fn: Callable[[], float]
    ) -> tuple[str, bool]:
        if not self._is_healthy():
            return await self._fallback.cb_before_call(threshold, open_duration, now_fn)
        try:
            client, _ = self._get_async()
            open_val = await client.get(self.CB_OPEN_KEY)
            if open_val is not None:
                try:
                    opened_at = float(open_val)
                    if now_fn() - opened_at >= open_duration:
                        await client.delete(self.CB_OPEN_KEY)
                    else:
                        return "open", False
                except (TypeError, ValueError):
                    return "open", False

            failures_raw = await client.get(self.CB_FAILURES_KEY)
            failures = int(failures_raw) if failures_raw is not None else 0
            if failures >= threshold:
                acquired = await client.set(
                    self.CB_HALF_OPEN_LOCK_KEY,
                    "1",
                    nx=True,
                    ex=self.CB_HALF_OPEN_LOCK_TTL,
                )
                if acquired:
                    logger.info("Circuit breaker: transitioning to half-open")
                    return "half-open", True
                return "open", False
            return "closed", True
        except Exception as exc:
            self._mark_unhealthy("cb_before_call", exc)
            return await self._fallback.cb_before_call(threshold, open_duration, now_fn)

    async def cb_record_success(self, was_half_open: bool) -> None:
        if not self._is_healthy():
            await self._fallback.cb_record_success(was_half_open)
            return
        try:
            client, _ = self._get_async()
            await client.delete(
                self.CB_FAILURES_KEY,
                self.CB_OPEN_KEY,
                self.CB_HALF_OPEN_LOCK_KEY,
            )
            if was_half_open:
                logger.info("Circuit breaker: closed after successful half-open call")
        except Exception as exc:
            self._mark_unhealthy("cb_record_success", exc)
            await self._fallback.cb_record_success(was_half_open)

    async def cb_record_failure(
        self,
        was_half_open: bool,
        threshold: int,
        open_duration: float,
        now_fn: Callable[[], float],
    ) -> tuple[int, bool]:
        if not self._is_healthy():
            return await self._fallback.cb_record_failure(was_half_open, threshold, open_duration, now_fn)
        failure_ttl = max(60, int(open_duration) * 2)
        open_ex = max(1, int(open_duration))
        try:
            client, _ = self._get_async()
            if was_half_open:
                await client.set(
                    self.CB_OPEN_KEY,
                    str(now_fn()),
                    nx=True,
                    ex=open_ex,
                )
                await client.expire(self.CB_FAILURES_KEY, failure_ttl)
                await client.delete(self.CB_HALF_OPEN_LOCK_KEY)
                raw = await client.get(self.CB_FAILURES_KEY)
                count = int(raw) if raw is not None else threshold
                return count, True

            new_count = int(await client.incr(self.CB_FAILURES_KEY))
            await client.expire(self.CB_FAILURES_KEY, failure_ttl)
            if new_count >= threshold:
                await client.set(
                    self.CB_OPEN_KEY,
                    str(now_fn()),
                    nx=True,
                    ex=open_ex,
                )
                return new_count, True
            return new_count, False
        except Exception as exc:
            self._mark_unhealthy("cb_record_failure", exc)
            return await self._fallback.cb_record_failure(was_half_open, threshold, open_duration, now_fn)

    async def cb_get_state(self, threshold: int, open_duration: float, timeout: float) -> dict[str, Any]:
        if not self._is_healthy():
            return await self._fallback.cb_get_state(threshold, open_duration, timeout)
        try:
            client, _ = self._get_async()
            open_val = await client.get(self.CB_OPEN_KEY)
            failures_raw = await client.get(self.CB_FAILURES_KEY)
            failures = int(failures_raw) if failures_raw is not None else 0
            if open_val is not None:
                state = "open"
            elif failures >= threshold:
                lock_val = await client.get(self.CB_HALF_OPEN_LOCK_KEY)
                state = "half-open" if lock_val is not None else "open"
            else:
                state = "closed"
            return {
                "state": state,
                "failure_count": failures,
                "threshold": threshold,
                "open_duration_sec": open_duration,
                "timeout_sec": timeout,
            }
        except Exception as exc:
            self._mark_unhealthy("cb_get_state", exc)
            return await self._fallback.cb_get_state(threshold, open_duration, timeout)

    def cb_get_state_sync(self, threshold: int, open_duration: float, timeout: float) -> dict[str, Any]:
        if not self._is_healthy():
            return self._fallback.cb_get_state_sync(threshold, open_duration, timeout)
        try:
            open_val = self._sync_client.get(self.CB_OPEN_KEY)
            failures_raw = self._sync_client.get(self.CB_FAILURES_KEY)
            failures = int(failures_raw) if failures_raw is not None else 0
            if open_val is not None:
                state = "open"
            elif failures >= threshold:
                lock_val = self._sync_client.get(self.CB_HALF_OPEN_LOCK_KEY)
                state = "half-open" if lock_val is not None else "open"
            else:
                state = "closed"
            return {
                "state": state,
                "failure_count": failures,
                "threshold": threshold,
                "open_duration_sec": open_duration,
                "timeout_sec": timeout,
            }
        except Exception as exc:
            self._mark_unhealthy("cb_get_state_sync", exc)
            return self._fallback.cb_get_state_sync(threshold, open_duration, timeout)

    def cb_reset(self) -> None:
        self._fallback.cb_reset()
        self.reset_health()
        try:
            self._sync_client.delete(
                self.CB_FAILURES_KEY,
                self.CB_OPEN_KEY,
                self.CB_HALF_OPEN_LOCK_KEY,
            )
        except Exception:
            pass

    def spend_seed(self, file_total: float) -> float:
        rounded = round(file_total, 6)
        if not self._is_healthy():
            return rounded
        try:
            self._sync_client.set(self.SPEND_KEY, str(rounded), nx=True)
            val = self._sync_client.get(self.SPEND_KEY)
            return round(float(val), 6) if val is not None else rounded
        except Exception as exc:
            self._mark_unhealthy("spend_seed", exc)
            return rounded

    def spend_get(self, reseed_fn: Callable[[], float], fallback_total: float) -> float:
        if not self._is_healthy():
            return round(fallback_total, 6)
        try:
            val = self._sync_client.get(self.SPEND_KEY)
            if val is None:
                file_total = round(reseed_fn(), 6)
                self._sync_client.set(self.SPEND_KEY, str(file_total), nx=True)
                val = self._sync_client.get(self.SPEND_KEY)
                return round(float(val), 6) if val is not None else file_total
            return round(float(val), 6)
        except Exception as exc:
            self._mark_unhealthy("spend_get", exc)
            return round(fallback_total, 6)

    def spend_incr(self, delta: float, reseed_fn: Callable[[], float], fallback_total: float) -> float:
        if not self._is_healthy():
            return round(fallback_total, 6)
        try:
            val = self._sync_client.get(self.SPEND_KEY)
            if val is None:
                file_total = round(reseed_fn(), 6)
                self._sync_client.set(self.SPEND_KEY, str(file_total), nx=True)
                val = self._sync_client.get(self.SPEND_KEY)
                return round(float(val), 6) if val is not None else file_total
            new_val = self._sync_client.incrbyfloat(self.SPEND_KEY, delta)
            return round(float(new_val), 6)
        except Exception as exc:
            self._mark_unhealthy("spend_incr", exc)
            return round(fallback_total, 6)

    def emergency_allow(self, user_id: str, limit: int, window_sec: int) -> bool | None:
        if not self._is_healthy():
            return True  # Emergency cap fails OPEN when Redis is unavailable
        key = f"rl:emergency:{user_id}"
        try:
            res = self._emergency_script(keys=[key], args=[limit, window_sec])
            return bool(int(res))
        except Exception as exc:
            self._mark_unhealthy("emergency_allow", exc)
            return True  # Fail OPEN on Redis error


_state_backend: StateBackend | None = None


def init_state_backend(
    redis_url: str | None = None,
    async_client: aioredis.Redis | None = None,
    sync_client: redis.Redis | None = None,
) -> StateBackend:
    """Initialize global state backend from REDIS_URL (or injected clients)."""
    global _state_backend
    url = settings.REDIS_URL if redis_url is None else redis_url
    if url or async_client is not None:
        _state_backend = RedisBackend(
            redis_url=url or "redis://localhost:6379/0",
            async_client=async_client,
            sync_client=sync_client,
            timeout_sec=settings.REDIS_TIMEOUT_MS / 1000.0,
        )
    else:
        _state_backend = MemoryBackend()
    return _state_backend


def get_state_backend() -> StateBackend:
    """Get or lazily initialize the global state backend."""
    global _state_backend
    if _state_backend is None:
        return init_state_backend()
    return _state_backend
