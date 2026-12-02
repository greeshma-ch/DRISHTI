"""Circuit Breaker for Meta API calls (P4).

Delegates state to StateBackend (RedisBackend when REDIS_URL is configured,
MemoryBackend otherwise).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from .config import settings
from .state_backend import get_state_backend

logger = logging.getLogger(__name__)

# Config from settings
_OPEN_THRESHOLD = settings.CIRCUIT_BREAKER_THRESHOLD  # 3
_OPEN_DURATION = settings.CIRCUIT_BREAKER_OPEN_DURATION  # 30s
_TIMEOUT = settings.CIRCUIT_BREAKER_TIMEOUT  # 8s

# Degraded result returned when circuit is open or half-open fails
DEGRADED_RESULT = {
    "status": "degraded",
    "reason": "circuit_open",
    "hazard": None,
    "hazards": [],
    "path_clear": False,
    "instruction": "Vision limited",
    "signage_text": [],
}


def _is_retryable_error(exc: Exception) -> bool:
    """Check if an exception should count as a circuit breaker failure.

    Failures counted: timeouts, connection errors, Meta 5xx, Meta 429
    NOT counted: JSONDecodeError (parse errors), other exceptions
    """
    if isinstance(exc, asyncio.TimeoutError):
        return True
    if isinstance(exc, (httpx.ConnectError, ConnectionError, OSError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status >= 500 or status == 429
    return False


async def call_with_circuit_breaker(coro, timeout: float | None = None) -> Any:
    """Execute a coroutine with circuit breaker protection.

    Args:
        coro: Awaitable to execute
        timeout: Per-attempt timeout in seconds (default from settings)

    Returns:
        Result from coro, or DEGRADED_RESULT dict if circuit is open/half-open fails
    """
    if timeout is None:
        timeout = _TIMEOUT

    backend = get_state_backend()
    state, permitted = await backend.cb_before_call(
        _OPEN_THRESHOLD, _OPEN_DURATION, lambda: time.time()
    )
    if not permitted:
        if hasattr(coro, "close"):
            coro.close()
        logger.warning("Circuit breaker: open, returning degraded result immediately")
        return DEGRADED_RESULT

    was_half_open = state == "half-open"

    try:
        result = await asyncio.wait_for(coro, timeout=timeout)
        await backend.cb_record_success(was_half_open)
        return result
    except TimeoutError:
        logger.warning("Circuit breaker: call timed out after %.1fs", timeout)
        failures, opened_now = await backend.cb_record_failure(
            was_half_open, _OPEN_THRESHOLD, _OPEN_DURATION, lambda: time.time()
        )
        logger.warning("Circuit breaker: failure %d/%d", failures, _OPEN_THRESHOLD)
        if opened_now:
            logger.error(
                "Circuit breaker: OPEN after %d failures, will retry after %.1fs",
                failures,
                _OPEN_DURATION,
            )
            return DEGRADED_RESULT
        raise
    except Exception as exc:
        if _is_retryable_error(exc):
            logger.warning("Circuit breaker: call failed (%s): %s", type(exc).__name__, exc)
            failures, opened_now = await backend.cb_record_failure(
                was_half_open, _OPEN_THRESHOLD, _OPEN_DURATION, lambda: time.time()
            )
            logger.warning("Circuit breaker: failure %d/%d", failures, _OPEN_THRESHOLD)
            if opened_now:
                logger.error(
                    "Circuit breaker: OPEN after %d failures, will retry after %.1fs",
                    failures,
                    _OPEN_DURATION,
                )
                return DEGRADED_RESULT
        raise


def get_circuit_state() -> dict[str, Any]:
    """Get current circuit breaker state for debugging/status."""
    return get_state_backend().cb_get_state_sync(
        _OPEN_THRESHOLD, _OPEN_DURATION, _TIMEOUT
    )


def reset_circuit_breaker() -> None:
    """Reset circuit breaker to closed state (for testing)."""
    get_state_backend().cb_reset()
