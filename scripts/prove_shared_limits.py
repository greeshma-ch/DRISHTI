"""Prove shared multi-worker limits, circuit breaker visibility, and measure /frame latency.

Starts two real uvicorn workers (ports 8001 and 8002) plus a local mock Meta HTTP
server, sends 40 concurrent alternating /frame requests (failing if elapsed > 1.0 s)
and circuit-breaker fault injection with REDIS_URL empty vs REDIS_URL=redis://localhost:6379/0,
runs a 100-request latency benchmark (MemoryBackend, local Redis, and hanging Redis-down
backoff), and writes measured results to docs/redis-evidence.md.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TextIO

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


def _tail_log(log_path: Path, lines: int = 40) -> str:
    if not log_path.exists():
        return "<no log file>"
    text = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(text[-lines:]) if text else "<empty log>"


def _wait_ready(
    url: str, proc: subprocess.Popen[bytes], log_path: Path, timeout_s: float = 30.0
) -> None:
    deadline = time.monotonic() + timeout_s
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = _tail_log(log_path)
                raise RuntimeError(
                    f"Worker at {url} exited early (code {proc.returncode}). Log tail ({log_path}):\n{tail}"
                )
            try:
                r = client.get(f"{url}/health")
                if r.status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.2)
                continue
            time.sleep(0.2)
    tail = _tail_log(log_path)
    raise RuntimeError(f"Worker at {url} did not become ready within {timeout_s}s. Log tail ({log_path}):\n{tail}")


def _wait_ports_free(ports: tuple[int, ...], timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    for port in ports:
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    time.sleep(0.1)
            except OSError:
                break
        else:
            raise RuntimeError(f"Port {port} remained in use after {timeout_s}s")


def _start_worker(
    port: int, redis_url: str, meta_url: str, rate_limit_db: str
) -> tuple[subprocess.Popen[bytes], Path, TextIO]:
    env = os.environ.copy()
    for proxy_var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env.pop(proxy_var, None)
    env["PYTHONPATH"] = "."
    env["REDIS_URL"] = redis_url
    env["META_BASE_URL"] = meta_url
    env["MODEL_API_KEY"] = "test-key"
    env["EMERGENCY_DRY_RUN"] = "true"
    env["EMERGENCY_HMAC_SECRET"] = "prove-secret"
    env["RATE_LIMIT_DB_PATH"] = rate_limit_db

    log_path = Path(tempfile.gettempdir()) / f"drishti_worker_{port}.log"
    log_fh = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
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
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    return proc, log_path, log_fh


def _stop_worker(proc: subprocess.Popen[bytes] | None, log_fh: TextIO | None) -> None:
    if proc is not None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    if log_fh is not None:
        log_fh.close()


def _cleanup_db_files(db_path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


async def _send_40_concurrent(user_id: str) -> tuple[int, int, float]:
    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
        async def _one(i: int) -> int:
            port = 8001 if i % 2 == 0 else 8002
            resp = await client.post(
                f"http://127.0.0.1:{port}/frame",
                headers={"X-User-Id": user_id},
                files={"file": ("f.jpg", b"\xff\xd8\xff\xe0dummy", "image/jpeg")},
                data={"timestamp": str(time.time()), "lang": "en"},
            )
            return resp.status_code

        statuses = await asyncio.gather(*[_one(i) for i in range(40)])
    elapsed_s = round(time.perf_counter() - t0, 3)
    admitted = sum(1 for s in statuses if s == 200)
    rejected = sum(1 for s in statuses if s == 429)
    return admitted, rejected, elapsed_s


def _run_dual_worker_probe(redis_url: str, meta_url: str) -> dict[str, object]:
    if redis_url:
        r = redis.Redis.from_url(redis_url, decode_responses=True)
        r.flushdb()
        r.close()

    db1 = str(Path(tempfile.gettempdir()) / "drishti_rl_w1.sqlite")
    db2 = str(Path(tempfile.gettempdir()) / "drishti_rl_w2.sqlite")
    _cleanup_db_files(db1)
    _cleanup_db_files(db2)

    _MockMetaState.fail_mode = False
    _wait_ports_free((8001, 8002))

    w1: subprocess.Popen[bytes] | None = None
    w2: subprocess.Popen[bytes] | None = None
    fh1: TextIO | None = None
    fh2: TextIO | None = None
    try:
        w1, log1, fh1 = _start_worker(8001, redis_url, meta_url, db1)
        _wait_ready("http://127.0.0.1:8001", w1, log1)

        w2, log2, fh2 = _start_worker(8002, redis_url, meta_url, db2)
        _wait_ready("http://127.0.0.1:8002", w2, log2)

        # Warm async Redis connection pool and Lua script on each worker before the burst
        with httpx.Client(timeout=5.0, trust_env=False) as warm_client:
            for port in (8001, 8002):
                warm_client.post(
                    f"http://127.0.0.1:{port}/frame",
                    headers={"X-User-Id": f"warmup-{port}"},
                    files={"file": ("f.jpg", b"\xff\xd8\xff\xe0dummy", "image/jpeg")},
                    data={"timestamp": str(time.time()), "lang": "en"},
                )

        admitted, rejected, elapsed_s = asyncio.run(_send_40_concurrent("shared-proof-user"))
        if elapsed_s > 1.0:
            raise RuntimeError(
                f"40 concurrent requests took {elapsed_s}s (> 1.0s); not a valid burst (admitted={admitted})"
            )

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
        _stop_worker(w1, fh1)
        _stop_worker(w2, fh2)
        _wait_ports_free((8001, 8002))
        _cleanup_db_files(db1)
        _cleanup_db_files(db2)


def _measure_100_requests(redis_url: str, meta_url: str) -> dict[str, float]:
    if redis_url and not redis_url.endswith(":6399/0"):
        try:
            r = redis.Redis.from_url(redis_url, socket_connect_timeout=0.5, decode_responses=True)
            r.flushdb()
            r.close()
        except redis.RedisError as exc:
            print(f"Skipping flushdb: {exc}")

    db1 = str(Path(tempfile.gettempdir()) / "drishti_rl_bench.sqlite")
    _cleanup_db_files(db1)
    _MockMetaState.fail_mode = False
    _wait_ports_free((8001,))

    w1: subprocess.Popen[bytes] | None = None
    fh1: TextIO | None = None
    try:
        w1, log1, fh1 = _start_worker(8001, redis_url, meta_url, db1)
        _wait_ready("http://127.0.0.1:8001", w1, log1)
        latencies: list[float] = []
        with httpx.Client(timeout=5.0, trust_env=False) as client:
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
        p95 = round(s[94], 2)
        return {"p50_ms": p50, "p95_ms": p95}
    finally:
        _stop_worker(w1, fh1)
        _wait_ports_free((8001,))
        _cleanup_db_files(db1)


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

Two `uvicorn` workers (`127.0.0.1:8001` and `127.0.0.1:8002`) with mocked Meta API, 40 concurrent alternating `/frame` requests for the same `X-User-Id` (burst fails if `elapsed_s > 1.0`), followed by 3 injected Meta `500` responses on worker A (`8001`) and 1 `/frame` check on worker B (`8002`).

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
