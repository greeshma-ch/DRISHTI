# Redis Shared State Evidence

- **Date**: 2026-12-02 17:42 UTC
- **Machine**: Linux 6.18.33.2-microsoft-standard-WSL2 (x86_64), Python 3.12.3, Redis 7.0.15
- **Exact command**: `python scripts/prove_shared_limits.py`

## 1. Dual-Worker Shared Rate Limit & Circuit Breaker Proof

Two `uvicorn` workers (`127.0.0.1:8001` and `127.0.0.1:8002`) with mocked Meta API, 40 concurrent alternating `/frame` requests for the same `X-User-Id` (burst fails if `elapsed_s > 1.0`), followed by 3 injected Meta `500` responses on worker A (`8001`) and 1 `/frame` check on worker B (`8002`).

| Mode | Requests Sent | Admitted (`200`) | Rate-Limited (`429`) | Elapsed (s) | Worker B Circuit Open After Worker A Faults |
|---|---:|---:|---:|---:|---|
| `REDIS_URL=""` (`MemoryBackend`) | 40 | 6 | 34 | 0.82 | False (`status=unknown`, `finish_reason=error`) |
| `REDIS_URL="redis://localhost:6379/0"` (`RedisBackend`) | 40 | 3 | 37 | 0.672 | True (`status=degraded`, `finish_reason=circuit_open`) |

## 2. 100-Request `/frame` Latency Benchmark (Mocked Meta API)

100 sequential `/frame` requests to a live `uvicorn` worker on `127.0.0.1:8001` (distinct `X-User-Id` per request so rate limiter admits all 100).

| Backend Mode | p50 (ms) | p95 (ms) | Delta vs MemoryBackend (p50 / p95 ms) |
|---|---:|---:|---:|
| `MemoryBackend` (`REDIS_URL=""`) | 45.61 | 63.46 | 0.00 / 0.00 |
| Local Redis (`redis://localhost:6379/0`) | 48.46 | 62.82 | +2.85 / -0.64 |
| Redis down (hanging socket, 80 ms timeout + 5 s backoff) | 48.38 | 74.89 | +2.77 / +11.43 |
