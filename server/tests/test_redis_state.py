"""Tests for RedisBackend, MemoryBackend fallback, Lua rate limiter, and multi-worker state."""

from __future__ import annotations

import json
import logging
import socket
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis
import fakeredis.aioredis
import httpx
import pytest
import redis
from httpx import ASGITransport, AsyncClient, Response

import server.meta_client as mc
import server.state_backend as sb
from server.app import app
from server.circuit_breaker import DEGRADED_RESULT, call_with_circuit_breaker
from server.emergency import check_emergency_rate_limit
from server.meta_client import PerceptionResult, _load_spend_total, get_total_spend, record_spend
from server.rate_limiter import RateLimiter
from server.state_backend import RedisBackend


@pytest.fixture(autouse=True)
def restore_state_backend():
    """Restore default state backend after each test."""
    prev = sb._state_backend
    yield
    sb._state_backend = prev
    mc._total_spend_usd = 0.0
    mc._spend_loaded = False


def _make_fake_redis_pair(server: fakeredis.FakeServer | None = None) -> tuple[fakeredis.FakeServer, RedisBackend]:
    srv = server or fakeredis.FakeServer()
    async_r = fakeredis.aioredis.FakeRedis(server=srv, decode_responses=True)
    sync_r = fakeredis.FakeRedis(server=srv, decode_responses=True)
    backend = RedisBackend(
        redis_url="redis://fake:6379/0",
        async_client=async_r,
        sync_client=sync_r,
    )
    return srv, backend


@pytest.mark.asyncio
async def test_lua_rate_limiter_token_bucket() -> None:
    """Lua script on rl:{user}:{endpoint} enforces burst, retry_after, and dry_run check."""
    _, backend = _make_fake_redis_pair()
    sb._state_backend = backend

    limiter = RateLimiter(Path(tempfile.mktemp(suffix=".sqlite")))
    try:
        # Burst of 3 allowed for frame
        for _ in range(3):
            allowed, retry_after = await limiter._async_consume("u1", "frame", 1)
            assert allowed is True
            assert retry_after == 0

        # Dry-run check reports limited without mutating
        allowed_chk, retry_chk = await limiter._async_check_limit("u1", "frame")
        assert allowed_chk is False
        assert retry_chk >= 1

        # 4th consume is rejected
        allowed, retry_after = await limiter._async_consume("u1", "frame", 1)
        assert allowed is False
        assert retry_after >= 1

        # Key exists in Redis with expected rl:{user}:{endpoint} name
        assert await backend._async_client.exists("rl:u1:frame") == 1

        # Geocode is global across users
        ok1, _ = await limiter._async_consume("u1", "geocode", 1)
        ok2, _ = await limiter._async_consume("u2", "geocode", 1)
        assert ok1 is True
        assert ok2 is False
        assert await backend._async_client.exists("rl:__global__:geocode") == 1
    finally:
        limiter.close()


@pytest.mark.asyncio
async def test_circuit_breaker_redis_keys_and_semantics() -> None:
    """Circuit breaker uses TTL failure counter, NX EX 30 open flag, and NX EX 10 half-open lock."""
    _, backend = _make_fake_redis_pair()
    sb._state_backend = backend

    async def fail_coro():
        raise ConnectionError("boom")

    async def ok_coro():
        return "ok"

    # 2 failures: closed, exception re-raised, cb:failures has TTL
    for expected in (1, 2):
        with pytest.raises(ConnectionError):
            await call_with_circuit_breaker(fail_coro())
        assert await backend._async_client.get("cb:failures") == str(expected)
        assert await backend._async_client.ttl("cb:failures") > 0

    # 3rd failure: opens with cb:open EX 30 and returns DEGRADED_RESULT
    res3 = await call_with_circuit_breaker(fail_coro())
    assert res3 == DEGRADED_RESULT
    open_ttl = await backend._async_client.ttl("cb:open")
    assert 1 <= open_ttl <= 30

    # While open, coro is not called
    called = False

    async def never_called():
        nonlocal called
        called = True
        return "ok"

    assert await call_with_circuit_breaker(never_called()) == DEGRADED_RESULT
    assert called is False

    # Simulate cb:open expiring -> half-open probe acquires cb:half_open_lock (EX 10)
    await backend._async_client.delete("cb:open")
    # Hold half-open lock from another worker -> second worker gets degraded immediately
    await backend._async_client.set("cb:half_open_lock", "1", nx=True, ex=10)
    assert await backend._async_client.ttl("cb:half_open_lock") <= 10
    assert await call_with_circuit_breaker(never_called()) == DEGRADED_RESULT
    assert called is False

    # Release lock and probe fails -> reopens cb:open
    await backend._async_client.delete("cb:half_open_lock")
    assert await call_with_circuit_breaker(fail_coro()) == DEGRADED_RESULT
    assert await backend._async_client.exists("cb:open") == 1

    # Expire cb:open again and probe succeeds -> closes circuit and clears keys
    await backend._async_client.delete("cb:open")
    assert await call_with_circuit_breaker(ok_coro()) == "ok"
    assert await backend._async_client.exists("cb:failures") == 0
    assert await backend._async_client.exists("cb:open") == 0
    assert await backend._async_client.exists("cb:half_open_lock") == 0


def test_spend_guard_two_workers_sequential_seed_and_reseed(tmp_path: Path) -> None:
    """Two workers start sequentially: SET NX preserves live total; missing key reseeds from file."""
    spend_file = tmp_path / "spend.jsonl"
    spend_file.write_text(json.dumps({"est_cost_usd": 10.0}) + "\n", encoding="utf-8")

    srv = fakeredis.FakeServer()
    _, backend1 = _make_fake_redis_pair(srv)
    _, backend2 = _make_fake_redis_pair(srv)

    with patch.object(mc, "SPEND_LOG", spend_file):
        # Worker 1 starts and seeds spend:total_usd = 10.0
        sb._state_backend = backend1
        mc._spend_loaded = False
        mc._total_spend_usd = 0.0
        assert _load_spend_total() == 10.0
        assert float(backend1._sync_client.get("spend:total_usd")) == 10.0

        # Worker 1 records $5.00 more -> file and Redis both at 15.0
        record_spend("muse-spark-1.3", 100, 50, 1, 5.0)
        assert get_total_spend() == 15.0

        # Worker 2 starts later with stale or matching file: SET NX does not clobber 15.0
        sb._state_backend = backend2
        mc._spend_loaded = False
        mc._total_spend_usd = 0.0
        _load_spend_total()
        assert get_total_spend() == 15.0

        # If Redis key disappears at read time, get_total_spend reseeds from eval/spend.jsonl
        backend2._sync_client.delete("spend:total_usd")
        assert backend2._sync_client.get("spend:total_usd") is None
        assert get_total_spend() == 15.0
        assert float(backend2._sync_client.get("spend:total_usd")) == 15.0


def test_emergency_cap_in_redis_and_fail_open_when_down() -> None:
    """Emergency per-user cap enforces 10/hr in Redis and fails OPEN if Redis is down."""
    _, backend = _make_fake_redis_pair()
    sb._state_backend = backend

    for _ in range(10):
        assert check_emergency_rate_limit("emg_user") is True
    assert check_emergency_rate_limit("emg_user") is False

    # Now break Redis -> emergency cap MUST fail OPEN
    broken_sync = MagicMock()
    broken_sync.register_script.return_value = MagicMock(side_effect=redis.ConnectionError("down"))
    broken_async = MagicMock()
    broken_backend = RedisBackend(
        redis_url="redis://down:6379/0",
        async_client=broken_async,
        sync_client=broken_sync,
    )
    sb._state_backend = broken_backend
    assert check_emergency_rate_limit("emg_user") is True


@pytest.mark.asyncio
async def test_two_app_instances_sharing_fakeredis() -> None:
    """Rate limit and open circuit breaker in worker A are immediately visible to worker B."""
    srv = fakeredis.FakeServer()
    _, backend_a = _make_fake_redis_pair(srv)
    _, backend_b = _make_fake_redis_pair(srv)

    fake_perception = PerceptionResult(
        status="clear", hazard=None, hazards=[], path_clear=True, instruction="", signage_text=[]
    )
    fake_usage = {"input_tokens": 10, "output_tokens": 5, "est_cost_usd": 0.0, "finish_reason": "stop"}

    transport = ASGITransport(app=app)
    with patch("server.app.analyze_frame", AsyncMock(return_value=(fake_perception, fake_usage, 10.0, {}))):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Worker A consumes all 3 burst tokens for user-shared
            sb._state_backend = backend_a
            for _ in range(3):
                r = await client.post(
                    "/frame",
                    headers={"X-User-Id": "user-shared"},
                    files={"file": ("a.jpg", b"img", "image/jpeg")},
                    data={"timestamp": "1.0", "lang": "en"},
                )
                assert r.status_code == 200

            # Worker B sees exhausted bucket immediately -> 429
            sb._state_backend = backend_b
            r_b = await client.post(
                "/frame",
                headers={"X-User-Id": "user-shared"},
                files={"file": ("a.jpg", b"img", "image/jpeg")},
                data={"timestamp": "2.0", "lang": "en"},
            )
            assert r_b.status_code == 429
            assert r_b.json()["reason"] == "rate_limited"

    # Part B: Open circuit breaker on Worker A with Meta 500s -> Worker B sees degraded immediately
    err_resp = Response(500, json={"error": "err"}, request=httpx.Request("POST", "http://test"))
    mock_http = AsyncMock()
    mock_http.post = AsyncMock(return_value=err_resp)

    sb._state_backend = backend_a
    for _ in range(3):
        await mc.analyze_frame(b"img", lang="en", client=mock_http)

    sb._state_backend = backend_b
    mock_http_b = AsyncMock()
    result_b, usage_b, _, _ = await mc.analyze_frame(b"img", lang="en", client=mock_http_b)
    assert result_b.status == "degraded"
    assert "Vision limited" in result_b.instruction
    assert usage_b.get("error") == "circuit_open"
    mock_http_b.post.assert_not_called()


@pytest.mark.asyncio
async def test_redis_down_frame_works_and_degraded_spoken_unchanged(caplog) -> None:
    """When Redis is down, /frame still works via MemoryBackend and logs once per 30 s."""
    caplog.set_level(logging.WARNING, logger="server.state_backend")
    broken_async = MagicMock()
    broken_async.register_script.return_value = AsyncMock(side_effect=redis.ConnectionError("refused"))
    broken_async.get = AsyncMock(side_effect=redis.ConnectionError("refused"))
    broken_async.incr = AsyncMock(side_effect=redis.ConnectionError("refused"))
    broken_async.delete = AsyncMock(side_effect=redis.ConnectionError("refused"))

    broken_sync = MagicMock()
    broken_sync.register_script.return_value = MagicMock(side_effect=redis.ConnectionError("refused"))
    broken_sync.get = MagicMock(side_effect=redis.ConnectionError("refused"))
    broken_sync.set = MagicMock(side_effect=redis.ConnectionError("refused"))

    backend = RedisBackend(
        redis_url="redis://127.0.0.1:6399/0",
        async_client=broken_async,
        sync_client=broken_sync,
    )
    sb._state_backend = backend

    # Inject 3 Meta 500s while Redis is down -> MemoryBackend fallback still opens breaker & speaks degraded
    err_resp = Response(500, json={"error": "err"}, request=httpx.Request("POST", "http://test"))
    mock_http = AsyncMock()
    mock_http.post = AsyncMock(return_value=err_resp)

    results = []
    for _ in range(3):
        res, _, _, _ = await mc.analyze_frame(b"img", lang="en", client=mock_http)
        results.append(res)

    assert results[-1].status == "degraded"
    assert results[-1].instruction == "Vision limited, moving-object alerts only"

    # Multiple failures within 30s only emit 1 warning log
    warn_logs = [r for r in caplog.records if "Redis unavailable" in r.message]
    assert len(warn_logs) == 1

    # /frame endpoint still returns 200 when Meta succeeds
    fake_perception = PerceptionResult(
        status="clear", hazard=None, hazards=[], path_clear=True, instruction="", signage_text=[]
    )
    fake_usage = {"input_tokens": 10, "output_tokens": 5, "est_cost_usd": 0.0, "finish_reason": "stop"}
    transport = ASGITransport(app=app)
    with patch("server.app.analyze_frame", AsyncMock(return_value=(fake_perception, fake_usage, 5.0, {}))):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/frame",
                headers={"X-User-Id": "redis-down-user"},
                files={"file": ("a.jpg", b"img", "image/jpeg")},
                data={"timestamp": "1.0", "lang": "en"},
            )
            assert resp.status_code == 200


@pytest.mark.asyncio
async def test_hanging_redis_timeout_backoff_deterministic() -> None:
    """Hanging Redis socket accepts 1 connection, hits 80 ms timeout once, then skips Redis for 5 s."""
    # Start a TCP server that accepts connections and never responds (simulates hanging Redis)
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(16)
    port = srv_sock.getsockname()[1]
    accepted: list[socket.socket] = []
    stop_event = threading.Event()

    def _accept_loop() -> None:
        srv_sock.settimeout(0.1)
        while not stop_event.is_set():
            try:
                conn, _ = srv_sock.accept()
                accepted.append(conn)
            except TimeoutError:
                continue
            except OSError:
                break

    t = threading.Thread(target=_accept_loop, daemon=True)
    t.start()

    fake_perception = PerceptionResult(
        status="clear", hazard=None, hazards=[], path_clear=True, instruction="", signage_text=[]
    )
    fake_usage = {"input_tokens": 10, "output_tokens": 5, "est_cost_usd": 0.0, "finish_reason": "stop"}

    try:
        hang_backend = RedisBackend(redis_url=f"redis://127.0.0.1:{port}/0", timeout_sec=0.08)
        sb._state_backend = hang_backend
        hang_lat: list[float] = []
        transport = ASGITransport(app=app)
        with patch("server.app.analyze_frame", AsyncMock(return_value=(fake_perception, fake_usage, 1.0, {}))):
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                for i in range(10):
                    t0 = time.perf_counter()
                    r = await client.post(
                        "/frame",
                        headers={"X-User-Id": f"hang-u-{i}"},
                        files={"file": ("a.jpg", b"img", "image/jpeg")},
                        data={"timestamp": "1.0", "lang": "en"},
                    )
                    assert r.status_code == 200
                    hang_lat.append((time.perf_counter() - t0) * 1000.0)

        # Deterministic assertions: 1 accepted connection, >=50ms first timeout, <40ms on all later calls
        assert len(accepted) == 1
        assert hang_lat[0] >= 50.0
        assert all(ms < 40.0 for ms in hang_lat[1:]), f"Expected all later calls < 40 ms, got {hang_lat[1:]}"
        assert not hang_backend._is_healthy()
    finally:
        stop_event.set()
        for c in accepted:
            c.close()
        srv_sock.close()
        t.join(timeout=1.0)


@pytest.mark.asyncio
async def test_redis_timeout_ms_override_reaches_clients(monkeypatch) -> None:
    """Setting REDIS_TIMEOUT_MS=500 configures 0.5s socket_timeout on both sync and async clients."""
    from server.config import settings

    monkeypatch.setattr(settings, "REDIS_TIMEOUT_MS", 500.0)
    backend = sb.init_state_backend(redis_url="redis://localhost:6379/0")
    assert isinstance(backend, RedisBackend)
    async_client, _ = backend._get_async()
    assert backend._sync_client.connection_pool.connection_kwargs["socket_timeout"] == 0.5
    assert backend._sync_client.connection_pool.connection_kwargs["socket_connect_timeout"] == 0.5
    assert async_client.connection_pool.connection_kwargs["socket_timeout"] == 0.5
    assert async_client.connection_pool.connection_kwargs["socket_connect_timeout"] == 0.5
