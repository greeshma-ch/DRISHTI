# Redis Shared State Evidence

- **Date**: 2026-12-02 10:40 UTC
- **Machine**: Windows 11 (AMD64), Python 3.14.0, Redis 7.0.15
- **Exact command**: `python scripts/prove_shared_limits.py`

## 1. Dual-Worker Shared Rate Limit & Circuit Breaker Proof

Two `uvicorn` workers (`127.0.0.1:8001` and `127.0.0.1:8002`) with mocked Meta API, 40 alternating `/frame` requests for the same `X-User-Id`, followed by 3 injected Meta `500` responses on worker A (`8001`) and 1 `/frame` check on worker B (`8002`).

| Mode | Requests Sent | Admitted (`200`) | Rate-Limited (`429`) | Elapsed (s) | Worker B Circuit Open After Worker A Faults |
|---|---:|---:|---:|---:|---|
| `REDIS_URL=""` (`MemoryBackend`) | 40 | 6 | 34 | 0.44 | False (`status=unknown`, `finish_reason=error`) |
| `REDIS_URL="redis://localhost:6379/0"` (`RedisBackend`) | 40 | 3 | 37 | 0.49 | True (`status=degraded`, `finish_reason=circuit_open`) |

## 2. 100-Request `/frame` Latency Benchmark (Mocked Meta API)

100 sequential `/frame` requests to a live `uvicorn` worker on `127.0.0.1:8001` (distinct `X-User-Id` per request so rate limiter admits all 100).

| Backend Mode | p50 (ms) | p95 (ms) | Delta vs MemoryBackend (p50 / p95 ms) |
|---|---:|---:|---:|
| `MemoryBackend` (`REDIS_URL=""`) | 5.29 | 6.46 | 0.00 / 0.00 |
| Local Redis (`redis://localhost:6379/0`) | 8.83 | 11.26 | +3.54 / +4.80 |
| Redis down (hanging socket, 80 ms timeout + 5 s backoff) | 5.37 | 6.69 | +0.08 / +0.23 |
