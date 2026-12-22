#!/usr/bin/env python3
"""Tiny load smoke test for a RUNNING Revive server (stdlib only).

Server data dir is configurable via REVIVE_DATA_DIR / REVIVE_DB env in
server.py, but this script does not start a server: point it at one that
is already running with --base-url. It sends a small fixed total of
requests (default 20) split across /api/health and /api/catalog with a
small worker pool (default 4), and reports p50/p95/max latency + errors.
Exit non-zero if any request errors. Deliberately not a load hammer.

    python3 scripts/load_smoke.py [--base-url http://127.0.0.1:8766]
                                  [--requests 20] [--workers 4]
"""
import argparse
import math
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

PATHS = ("/api/health", "/api/catalog")


def percentile(values, pct):
    """Nearest-rank percentile; pct in 0..100. Empty -> 0.0."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = math.ceil((pct / 100.0) * len(ordered))
    return ordered[max(0, min(len(ordered) - 1, rank - 1))]


def _fetch(base_url, path, timeout=10.0):
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + path, timeout=timeout) as resp:
            resp.read()
            status = resp.status
        return (time.perf_counter() - started) * 1000.0, (None if status == 200 else f"HTTP {status}")
    except Exception as exc:  # urllib.error.URLError / HTTPError / OSError
        return (time.perf_counter() - started) * 1000.0, type(exc).__name__


def run(base_url, total=20, workers=4):
    jobs = [PATHS[i % len(PATHS)] for i in range(max(1, int(total)))]
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        results = list(pool.map(lambda p: _fetch(base_url, p), jobs))
    latencies = [ms for ms, _ in results]
    errors = sum(1 for _, err in results if err)
    return {
        "requests": len(results),
        "errors": errors,
        "p50_ms": round(percentile(latencies, 50), 2),
        "p95_ms": round(percentile(latencies, 95), 2),
        "max_ms": round(max(latencies) if latencies else 0.0, 2),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8766")
    ap.add_argument("--requests", type=int, default=20)
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args(argv)
    report = run(args.base_url, total=args.requests, workers=args.workers)
    print(f"load_smoke: requests={report['requests']} errors={report['errors']} "
          f"p50_ms={report['p50_ms']} p95_ms={report['p95_ms']} max_ms={report['max_ms']}")
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
