"""Pytest fixtures for isolating and warming Redis state across tests when REDIS_URL is set."""

from __future__ import annotations

import pytest
import redis

import server.state_backend as sb
from server.config import settings


@pytest.fixture(autouse=True)
def reset_redis_between_tests():
    """Flush live Redis DB and warm connection/Lua scripts before each test when REDIS_URL is set."""
    if settings.REDIS_URL:
        settings.REDIS_TIMEOUT_MS = 500.0
        if isinstance(sb._state_backend, sb.RedisBackend):
            sb._state_backend._timeout_sec = 0.5
            sb._state_backend.reset_health()
        try:
            r = redis.Redis.from_url(
                settings.REDIS_URL,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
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
