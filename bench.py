"""
Latency benchmark.

    python -m bench                    # measure both
    python -m bench --requests 200     # more samples
    python -m bench --pipeline-only    # skip the load test, just read history

Two numbers matter for this system, and they answer different questions.

**Acknowledgement latency** — how long `/webhook/github` takes to accept a job.
GitHub abandons a webhook after 10 seconds and marks the endpoint unhealthy,
so this is the number the whole queue-based design exists to protect. It should
sit in the tens of milliseconds regardless of how slow a review is.

**End-to-end review latency** — how long the full agent pipeline takes from
enqueue to completion. Measured from the event log of real runs, not simulated.
The gap between these two numbers *is* the architecture: if reviews take 40
seconds and acks take 40 milliseconds, the split is doing its job.

The load test sends real signed webhooks, so run it with the worker stopped
unless you want to pay for a few hundred reviews:

    docker compose stop nexus-worker
    python -m bench
    docker compose start nexus-worker

Jobs it creates are removed afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import statistics
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

GREEN, RED, AMBER, DIM, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[1m", "\033[0m"
)

GITHUB_WEBHOOK_TIMEOUT_MS = 10_000
BENCH_PREFIX = "bench-"


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (p / 100)
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def payload_for(n: int) -> dict:
    return {
        "action": "opened",
        "pull_request": {
            "number": 90_000 + n,
            "title": f"bench pull request {n}",
            "draft": False,
            "user": {"login": "bench-bot"},
        },
        "repository": {"full_name": "bench/repo"},
    }


async def measure_ack_latency(requests: int, base_url: str) -> dict:
    """
    Fire signed webhooks at the running API and time the acknowledgement.

    Uses the real endpoint over HTTP — signature verification, JSON parsing,
    Redis write and all. An in-process call would flatter the number by
    skipping the network and the ASGI server.
    """
    import httpx

    from config import get_settings

    settings = get_settings()
    if not settings.github_webhook_secret:
        raise SystemExit("GITHUB_WEBHOOK_SECRET is not set; the API would reject these.")

    delivery_ids: list[str] = []
    samples: list[float] = []
    statuses: dict[int, int] = {}

    async with httpx.AsyncClient(timeout=30) as client:
        # Warm up: first request pays for connection setup and lazy imports.
        for _ in range(3):
            body = json.dumps(payload_for(0)).encode()
            await client.post(
                f"{base_url}/webhook/github",
                content=body,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": f"{BENCH_PREFIX}warmup-{uuid.uuid4().hex[:8]}",
                    "X-Hub-Signature-256": sign(body, settings.github_webhook_secret),
                    "Content-Type": "application/json",
                },
            )

        for i in range(requests):
            delivery = f"{BENCH_PREFIX}{uuid.uuid4().hex[:12]}"
            delivery_ids.append(delivery)
            body = json.dumps(payload_for(i)).encode()

            started = time.perf_counter()
            response = await client.post(
                f"{base_url}/webhook/github",
                content=body,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": delivery,
                    "X-Hub-Signature-256": sign(body, settings.github_webhook_secret),
                    "Content-Type": "application/json",
                },
            )
            samples.append((time.perf_counter() - started) * 1000)
            statuses[response.status_code] = statuses.get(response.status_code, 0) + 1

    return {"samples": samples, "statuses": statuses, "delivery_ids": delivery_ids}


async def purge_bench_jobs() -> int:
    """Remove the jobs this benchmark created so it leaves no trace."""
    from config import get_settings
    from memory.redis_store import get_redis

    settings = get_settings()
    client = await get_redis()

    removed = 0
    for raw in await client.lrange(settings.QUEUE_MAIN, 0, -1):
        if BENCH_PREFIX in raw:
            removed += await client.lrem(settings.QUEUE_MAIN, 0, raw)
    return removed


async def pipeline_stats() -> dict:
    """
    End-to-end review durations, read from the event log of real runs.

    This is observed history rather than a synthetic measurement — every
    number here came from an agent actually reviewing something.
    """
    from utils import events

    stream = await events.recent(500)
    completed = [e for e in stream if e["kind"] == "job.completed"]
    durations = [e["duration_seconds"] for e in completed if e.get("duration_seconds")]

    tool_calls = sum(1 for e in stream if e["kind"] == "tool.call")
    failed = sum(1 for e in stream if e["kind"] == "job.failed")
    retried = sum(1 for e in stream if e["kind"] == "job.retry")

    return {
        "durations": durations,
        "tool_calls": tool_calls,
        "failed": failed,
        "retried": retried,
    }


def report_latency(result: dict, requests: int) -> None:
    samples = result["samples"]
    p50, p95, p99 = (percentile(samples, p) for p in (50, 95, 99))
    worst = max(samples)
    headroom = GITHUB_WEBHOOK_TIMEOUT_MS / worst if worst else 0

    print(f"\n{BOLD}Webhook acknowledgement latency{RESET}  {DIM}({requests} signed requests){RESET}")
    print(f"    p50            {p50:7.1f} ms")
    print(f"    p95            {p95:7.1f} ms")
    print(f"    p99            {p99:7.1f} ms")
    print(f"    worst          {worst:7.1f} ms")
    print(f"    mean           {statistics.mean(samples):7.1f} ms")
    print()
    print(f"    {DIM}GitHub's webhook timeout is {GITHUB_WEBHOOK_TIMEOUT_MS:,} ms.{RESET}")
    colour = GREEN if headroom > 20 else AMBER
    print(f"    Headroom       {colour}{headroom:,.0f}x{RESET} against the worst sample")

    if set(result["statuses"]) != {200}:
        print(f"    {RED}Non-200 responses: {result['statuses']}{RESET}")


def report_pipeline(stats: dict) -> None:
    durations = stats["durations"]
    print(f"\n{BOLD}End-to-end review latency{RESET}  {DIM}(from the event log of real runs){RESET}")

    if not durations:
        print(f"    {DIM}No completed jobs in the log. Run a few reviews first.{RESET}")
        return

    print(f"    reviews        {len(durations)}")
    print(f"    p50            {percentile(durations, 50):7.1f} s")
    print(f"    p95            {percentile(durations, 95):7.1f} s")
    print(f"    slowest        {max(durations):7.1f} s")
    print(f"    tool calls     {stats['tool_calls']}")
    if stats["retried"]:
        print(f"    retries        {stats['retried']} {DIM}(failures recovered, not lost){RESET}")
    if stats["failed"]:
        print(f"    failures       {stats['failed']}")


def report_headline(latency: dict, stats: dict) -> None:
    p95_ack = percentile(latency["samples"], 95)
    durations = stats["durations"]
    if not durations:
        return

    p50_review = percentile(durations, 50)
    ratio = (p50_review * 1000) / p95_ack if p95_ack else 0

    print(f"\n{BOLD}{'─' * 62}{RESET}")
    print(f"{BOLD}  The number for your resume{RESET}\n")
    print(f"    Acks in {GREEN}p95 {p95_ack:.0f} ms{RESET} while reviews take "
          f"{AMBER}p50 {p50_review:.0f} s{RESET} —")
    print(f"    a {BOLD}{ratio:,.0f}x{RESET} gap, absorbed by the queue, against a 10 s timeout.")
    print(f"\n    {DIM}That gap is the reason the API and the worker are separate{RESET}")
    print(f"    {DIM}processes. Without it every webhook would time out.{RESET}\n")


async def main() -> int:
    parser = argparse.ArgumentParser(description="Measure Nexus latency.")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--pipeline-only", action="store_true",
                        help="Skip the load test; only read the event log.")
    parser.add_argument("--keep", action="store_true",
                        help="Leave benchmark jobs in the queue.")
    args = parser.parse_args()

    from utils.logger import setup_logging

    setup_logging()

    print(f"\n{BOLD}Nexus benchmark{RESET}")

    latency = None
    if not args.pipeline_only:
        from workers.producer import queue_depths

        depth = (await queue_depths())["main"]
        if depth:
            print(f"  {AMBER}Queue already holds {depth} job(s); "
                  f"measuring anyway.{RESET}")

        print(f"  {DIM}Sending {args.requests} signed webhooks to {args.url}...{RESET}")
        try:
            latency = await measure_ack_latency(args.requests, args.url)
        except Exception as e:
            print(f"  {RED}Load test failed: {type(e).__name__}: {e}{RESET}")
            # The usual cause is running this before the stack is up. The
            # `tools` container only waits for Redis, so `nexus-api` is not
            # started for it and the hostname does not resolve.
            print(f"  {DIM}Start the stack first, then stop only the worker:{RESET}")
            print(f"  {DIM}    docker compose up -d{RESET}")
            print(f"  {DIM}    docker compose stop nexus-worker{RESET}\n")
            return 1

        report_latency(latency, args.requests)

        if not args.keep:
            removed = await purge_bench_jobs()
            print(f"\n  {DIM}Removed {removed} benchmark job(s) from the queue.{RESET}")

    stats = await pipeline_stats()
    report_pipeline(stats)

    if latency:
        report_headline(latency, stats)

    from memory.redis_store import close_redis

    await close_redis()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
