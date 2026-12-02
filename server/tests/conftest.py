"""Pytest fixtures for isolating and warming Redis state across tests when REDIS_URL is set."""

from __future__ import annotations

import pytest
import redis

import server.state_backend as sb
from server.config import settings


@pytest.fixture(autouse=True)
def reset_redis_between_tests():
    """Rebuild state backend with 500 ms test timeout, flush Redis DB, and warm Lua scripts."""
    if settings.REDIS_URL:
        settings.REDIS_TIMEOUT_MS = 500.0
        sb.init_state_backend(redis_url=settings.REDIS_URL)
        timeout_sec = settings.REDIS_TIMEOUT_MS / 1000.0
        try:
            r = redis.Redis.from_url(
                settings.REDIS_URL,
                socket_connect_timeout=timeout_sec,
                socket_timeout=timeout_sec,
                decode_responses=True,
            )
            r.flushdb()
            r.ping()
            r.script_load(sb.RATE_LIMIT_LUA)
            r.script_load(sb.EMERGENCY_WINDOW_LUA)
            r.close()
        except redis.RedisError:
            pass
    yield
