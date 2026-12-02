"""Pytest fixtures for isolating Redis state across tests when REDIS_URL is set."""

from __future__ import annotations

import pytest
import redis

import server.state_backend as sb
from server.config import settings


@pytest.fixture(autouse=True)
def reset_redis_between_tests():
    """Flush live Redis DB before each test when REDIS_URL is configured."""
    if settings.REDIS_URL:
        try:
            r = redis.Redis.from_url(settings.REDIS_URL, socket_connect_timeout=0.5, decode_responses=True)
            r.flushdb()
            r.close()
        except redis.RedisError:
            pass
        if isinstance(sb._state_backend, sb.RedisBackend):
            sb._state_backend.reset_health()
    yield
