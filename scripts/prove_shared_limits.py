"""Prove shared multi-worker limits, circuit breaker visibility, and measure /frame latency.

Starts two real uvicorn workers (ports 8001 and 8002) plus a local mock Meta HTTP
server, runs 40 alternating /frame requests and circuit-breaker fault injection
with REDIS_URL empty vs REDIS_URL=redis://localhost:6379/0, runs a 100-request
latency benchmark (MemoryBackend, local Redis, and hanging Redis-down backoff),
and writes measured results to docs/redis-evidence.md.
"""

from __future__ import annotations

import datetime
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import redis


class _MockMetaState:
    fail_mode: bool = False


class _MockMetaHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        if _MockMetaState.fail_mode:
            body = json.dumps({"error": "injected failure"}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        payload = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "hazards": [],
                                "path_clear": True,
                                "instruction": "",
                                "signage_text": [],
                            }
                        )
                    },
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def _wait_ready(url: str, proc: subprocess.Popen[bytes] | None = None, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            if proc is not None and proc.poll() is not None:
                out = (proc.stdout.read() if proc.stdout else b"").decode(errors="replace")
                err = (proc.stderr.read() if proc.stderr else b"").decode(errors="replace")
                raise RuntimeError(f"Worker at {url} exited early ({proc.returncode}): {out}\n{err}")
            try:
                r = client.get(f"{url}/health")
                if r.status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.2)
                continue
            time.sleep(0.2)
    if proc is not None:
        proc.terminate()
        try:
            out_b, err_b = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            out_b, err_b = b"", b""
        raise RuntimeError(
            f"Worker at {url} did not become ready within {timeout_s}s.\nSTDOUT: {out_b.decode(errors='replace')}\nSTDERR: {err_b.decode(errors='replace')}"
        )
    raise RuntimeError(f"Worker at {url} did not become ready within {timeout_s}s")


def _start_worker(
    port: int, redis_url: str, meta_url: str, rate_limit_db: str | None = None
) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    for proxy_var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env.pop(proxy_var, None)
    env["PYTHONPATH"] = "."
    env["REDIS_URL"] = redis_url
    env["META_BASE_URL"] = meta_url
    env["MODEL_API_KEY"] = "test-key"
    env["EMERGENCY_DRY_RUN"] = "true"
    env["EMERGENCY_HMAC_SECRET"] = "prove-secret"
    if rate_limit_db:
        env["RATE_LIMIT_DB_PATH"] = rate_limit_db
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "server.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _stop_worker(proc: subprocess.Popen[bytes]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _run_dual_worker_probe(redis_url: str, meta_url: str) -> dict[str, object]:
    if redis_url:
        r = redis.Redis.from_url(redis_url, decode_responses=True)
        r.flushdb()
        r.close()
    else:
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"eval/rate_limits.sqlite{suffix}")
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    _MockMetaState.fail_mode = False
    db1 = None if redis_url else "eval/rate_limits_w1.sqlite"
    db2 = None if redis_url else "eval/rate_limits_w2.sqlite"
    for p_str in (db1, db2):
        if p_str:
            for suffix in ("", "-wal", "-shm"):
                p = Path(f"{p_str}{suffix}")
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
    w1 = _start_worker(8001, redis_url, meta_url, rate_limit_db=db1)
    w2 = _start_worker(8002, redis_url, meta_url, rate_limit_db=db2)
    try:
        _wait_ready("http://127.0.0.1:8001", w1)
        _wait_ready("http://127.0.0.1:8002", w2)

        admitted = 0
        rejected = 0
        t0 = time.perf_counter()
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            for i in range(40):
                port = 8001 if i % 2 == 0 else 8002
                resp = client.post(
                    f"http://127.0.0.1:{port}/frame",
                    headers={"X-User-Id": "shared-proof-user"},
                    files={"file": ("f.jpg", b"\xff\xd8\xff\xe0dummy", "image/jpeg")},
                    data={"timestamp": str(time.time()), "lang": "en"},
                )
                if resp.status_code == 200:
                    admitted += 1
                elif resp.status_code == 429:
                    rejected += 1
        elapsed_s = round(time.perf_counter() - t0, 2)

        # Open circuit breaker on worker A (8001) using 3 injected Meta 500s
        _MockMetaState.fail_mode = True
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            for j in range(3):
                client.post(
                    "http://127.0.0.1:8001/frame",
                    headers={"X-User-Id": f"cb-trip-{j}"},
                    files={"file": ("f.jpg", b"\xff\xd8\xff\xe0dummy", "image/jpeg")},
                    data={"timestamp": str(time.time()), "lang": "en"},
                )

            # Check whether worker B (8002) returns degraded circuit_open immediately
            resp_b = client.post(
                "http://127.0.0.1:8002/frame",
                headers={"X-User-Id": "cb-check-worker-b"},
                files={"file": ("f.jpg", b"\xff\xd8\xff\xe0dummy", "image/jpeg")},
                data={"timestamp": str(time.time()), "lang": "en"},
            )
            body_b = resp_b.json()
            b_degraded = (
                body_b.get("perception", {}).get("status") == "degraded"
                and body_b.get("finish_reason") == "circuit_open"
            )

        return {
            "admitted": admitted,
            "rejected": rejected,
            "elapsed_s": elapsed_s,
            "worker_b_degraded": b_degraded,
            "worker_b_status": body_b.get("perception", {}).get("status"),
            "worker_b_finish_reason": body_b.get("finish_reason"),
        }
    finally:
        _MockMetaState.fail_mode = False
        _stop_worker(w1)
        _stop_worker(w2)


def _measure_100_requests(redis_url: str, meta_url: str) -> dict[str, float]:
    if redis_url and not redis_url.endswith(":6399/0"):
        try:
            r = redis.Redis.from_url(redis_url, socket_connect_timeout=0.5, decode_responses=True)
            r.flushdb()
            r.close()
        except redis.RedisError as exc:
            print(f"Skipping flushdb: {exc}")

    _MockMetaState.fail_mode = False
    w1 = _start_worker(8001, redis_url, meta_url)
    try:
        _wait_ready("http://127.0.0.1:8001", w1)
        latencies: list[float] = []
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            # Warmup request
            client.post(
                "http://127.0.0.1:8001/frame",
                headers={"X-User-Id": "bench-warmup"},
                files={"file": ("f.jpg", b"\xff\xd8\xff\xe0dummy", "image/jpeg")},
                data={"timestamp": "1.0", "lang": "en"},
            )
            for i in range(100):
                t0 = time.perf_counter()
                r = client.post(
                    "http://127.0.0.1:8001/frame",
                    headers={"X-User-Id": f"bench-u-{i}"},
                    files={"file": ("f.jpg", b"\xff\xd8\xff\xe0dummy", "image/jpeg")},
                    data={"timestamp": "1.0", "lang": "en"},
                )
                assert r.status_code == 200, f"Unexpected status {r.status_code}: {r.text}"
                latencies.append((time.perf_counter() - t0) * 1000.0)

        s = sorted(latencies)
        p50 = round(statistics.median(s), 2)
        p95 = round(s[94], 2)  # 95th percentile of 100 sorted samples (0-indexed 94)
        return {"p50_ms": p50, "p95_ms": p95}
    finally:
        _stop_worker(w1)


def _start_hanging_socket() -> tuple[int, threading.Event, threading.Thread, socket.socket, list[socket.socket]]:
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(16)
    port = srv_sock.getsockname()[1]
    accepted: list[socket.socket] = []
    stop_event = threading.Event()

    def _accept() -> None:
        srv_sock.settimeout(0.1)
        while not stop_event.is_set():
            try:
                conn, _ = srv_sock.accept()
                accepted.append(conn)
            except TimeoutError:
                continue
            except OSError:
                break

    t = threading.Thread(target=_accept, daemon=True)
    t.start()
    return port, stop_event, t, srv_sock, accepted


def main() -> None:
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockMetaHandler)
    meta_port = mock_srv.server_address[1]
    meta_url = f"http://127.0.0.1:{meta_port}/v1"
    meta_thread = threading.Thread(target=mock_srv.serve_forever, daemon=True)
    meta_thread.start()

    hang_port, hang_stop, hang_thread, hang_sock, hang_conns = _start_hanging_socket()

    try:
        print("Running dual-worker proof WITHOUT Redis (REDIS_URL='')...")
        no_redis_res = _run_dual_worker_probe("", meta_url)
        print("  Result:", no_redis_res)

        print(f"Running dual-worker proof WITH Redis ({redis_url})...")
        with_redis_res = _run_dual_worker_probe(redis_url, meta_url)
        print("  Result:", with_redis_res)

        print("Running 100-request latency benchmark: MemoryBackend...")
        mem_bench = _measure_100_requests("", meta_url)
        print("  Result:", mem_bench)

        print(f"Running 100-request latency benchmark: Local Redis ({redis_url})...")
        redis_bench = _measure_100_requests(redis_url, meta_url)
        print("  Result:", redis_bench)

        print(f"Running 100-request latency benchmark: Redis down (hanging port {hang_port})...")
        down_bench = _measure_100_requests(f"redis://127.0.0.1:{hang_port}/0", meta_url)
        print("  Result:", down_bench)

        added_p50 = round(redis_bench["p50_ms"] - mem_bench["p50_ms"], 2)
        added_p95 = round(redis_bench["p95_ms"] - mem_bench["p95_ms"], 2)

        redis_ver = redis.Redis.from_url(redis_url, decode_responses=True).info("server").get("redis_version", "unknown")
        now_str = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M UTC")
        machine_str = f"{platform.system()} {platform.release()} ({platform.machine()}), Python {platform.python_version()}, Redis {redis_ver}"

        md = f"""# Redis Shared State Evidence

- **Date**: {now_str}
- **Machine**: {machine_str}
- **Exact command**: `python scripts/prove_shared_limits.py`

## 1. Dual-Worker Shared Rate Limit & Circuit Breaker Proof

Two `uvicorn` workers (`127.0.0.1:8001` and `127.0.0.1:8002`) with mocked Meta API, 40 alternating `/frame` requests for the same `X-User-Id`, followed by 3 injected Meta `500` responses on worker A (`8001`) and 1 `/frame` check on worker B (`8002`).

| Mode | Requests Sent | Admitted (`200`) | Rate-Limited (`429`) | Elapsed (s) | Worker B Circuit Open After Worker A Faults |
|---|---:|---:|---:|---:|---|
| `REDIS_URL=""` (`MemoryBackend`) | 40 | {no_redis_res['admitted']} | {no_redis_res['rejected']} | {no_redis_res['elapsed_s']} | {no_redis_res['worker_b_degraded']} (`status={no_redis_res['worker_b_status']}`, `finish_reason={no_redis_res['worker_b_finish_reason']}`) |
| `REDIS_URL="{redis_url}"` (`RedisBackend`) | 40 | {with_redis_res['admitted']} | {with_redis_res['rejected']} | {with_redis_res['elapsed_s']} | {with_redis_res['worker_b_degraded']} (`status={with_redis_res['worker_b_status']}`, `finish_reason={with_redis_res['worker_b_finish_reason']}`) |

## 2. 100-Request `/frame` Latency Benchmark (Mocked Meta API)

100 sequential `/frame` requests to a live `uvicorn` worker on `127.0.0.1:8001` (distinct `X-User-Id` per request so rate limiter admits all 100).

| Backend Mode | p50 (ms) | p95 (ms) | Delta vs MemoryBackend (p50 / p95 ms) |
|---|---:|---:|---:|
| `MemoryBackend` (`REDIS_URL=""`) | {mem_bench['p50_ms']} | {mem_bench['p95_ms']} | 0.00 / 0.00 |
| Local Redis (`{redis_url}`) | {redis_bench['p50_ms']} | {redis_bench['p95_ms']} | {added_p50:+.2f} / {added_p95:+.2f} |
| Redis down (hanging socket, 80 ms timeout + 5 s backoff) | {down_bench['p50_ms']} | {down_bench['p95_ms']} | {down_bench['p50_ms'] - mem_bench['p50_ms']:+.2f} / {down_bench['p95_ms'] - mem_bench['p95_ms']:+.2f} |
"""
        Path("docs").mkdir(parents=True, exist_ok=True)
        Path("docs/redis-evidence.md").write_text(md, encoding="utf-8")
        print("Wrote docs/redis-evidence.md")
    finally:
        mock_srv.shutdown()
        mock_srv.server_close()
        hang_stop.set()
        for c in hang_conns:
            c.close()
        hang_sock.close()
        hang_thread.join(timeout=1.0)


if __name__ == "__main__":
    main()
