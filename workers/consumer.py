"""
Queue consumer — the agent worker process.

Lifecycle of a job:

  1. BRPOPLPUSH atomically moves the job MAIN → PROCESSING. If the worker dies
     now, the job is still in PROCESSING and the watchdog will recover it.
  2. Stamp `picked_up_at` on the in-flight copy. This is what makes the
     watchdog correct — see the note below.
  3. Idempotency check: already done? drop it.
  4. Run the LangGraph pipeline.
  5. Success → mark done, remove from PROCESSING.
     Failure → schedule a delayed retry, or send to the DLQ.

Why `picked_up_at` matters
--------------------------
The watchdog decides a job is stuck by comparing its timestamp against
PROCESSING_TIMEOUT_SECONDS. The original code compared against `enqueued_at`,
the moment the job entered the *main* queue. A job that waited five minutes
behind a busy queue was therefore declared stuck the instant a worker picked
it up — the watchdog would requeue it while it was actively being processed,
producing duplicate reviews under exactly the load where you least want them.
Stamping the pickup time makes the timeout measure what it claims to measure.
"""

from __future__ import annotations

import asyncio
import json
import signal
import time
from typing import Any

from config import get_settings
from memory.redis_store import close_redis, get_redis
from utils import events
from utils.logger import get_logger, setup_logging

settings = get_settings()
logger = get_logger(__name__)

_shutdown = asyncio.Event()


# ─── Idempotency ──────────────────────────────────────────────────────────────


async def is_already_processed(client, job_id: str) -> bool:
    return bool(await client.get(f"nexus:done:{job_id}"))


async def mark_as_done(client, job_id: str, ttl: int = 86_400) -> None:
    await client.setex(f"nexus:done:{job_id}", ttl, "1")


# ─── Failure paths ────────────────────────────────────────────────────────────


async def send_to_dlq(client, job: dict[str, Any], reason: str) -> None:
    """Park a job that has exhausted its retries for manual inspection."""
    job["dlq_reason"] = reason
    job["dlq_at"] = time.time()
    await client.lpush(settings.QUEUE_DEAD_LETTER, json.dumps(job))
    logger.error("job_sent_to_dlq", job_id=job.get("job_id"), reason=reason)
    await events.publish(
        events.JOB_DLQ, job_id=job.get("job_id"), reason=reason
    )

    try:
        from tools.slack_tools import send_slack_message

        await send_slack_message(
            f"🚨 *Nexus DLQ Alert*\n"
            f"Job `{job.get('job_id')}` failed after {settings.max_retries} retries.\n"
            f"Reason: {reason}\n"
            f"Repo: {job.get('payload', {}).get('repo', 'N/A')}\n"
            f"PR: #{job.get('payload', {}).get('pr_number', 'N/A')}\n"
            f"Manual review required.",
            title="Dead letter queue alert",
        )
    except Exception as e:
        logger.error("dlq_slack_alert_failed", error=str(e))


async def schedule_retry(client, job: dict[str, Any], error: str) -> None:
    """
    Schedule a retry without blocking the worker.

    The original implementation called `asyncio.sleep(60 * 2**retries)` inline,
    which parked the *entire consumer* for up to four minutes over one bad job
    while healthy jobs piled up behind it. Instead the job goes into a Redis
    sorted set scored by its ready-at time; the watchdog promotes it back to
    the main queue when it is due, and the consumer moves straight on.
    """
    retries = job.get("retries", 0) + 1
    delay = settings.retry_base_delay_seconds * (2 ** (retries - 1))
    ready_at = time.time() + delay

    job["retries"] = retries
    job["last_error"] = error[:500]
    job["last_failed_at"] = time.time()
    job["picked_up_at"] = None
    job["retry_ready_at"] = ready_at

    await client.zadd(settings.QUEUE_DELAYED, {json.dumps(job): ready_at})
    logger.info(
        "retry_scheduled", job_id=job.get("job_id"), attempt=retries, delay_s=delay
    )
    await events.publish(
        events.JOB_RETRY,
        job_id=job.get("job_id"),
        attempt=retries,
        delay_seconds=delay,
        error=error[:200],
    )


# ─── Processing ───────────────────────────────────────────────────────────────


async def process_job(job: dict[str, Any]) -> None:
    """Hand the job to the LangGraph agent pipeline."""
    from graph.nexus_graph import run_nexus_pipeline

    await run_nexus_pipeline(
        event_type=job["event_type"],
        payload=job["payload"],
        job_id=job.get("job_id"),
    )


async def handle_one(client, raw: str) -> None:
    """
    Handle a single job already sitting in the PROCESSING queue.

    Split out from the loop so tests can drive one job at a time without
    starting the infinite consumer.
    """
    try:
        job = json.loads(raw)
    except json.JSONDecodeError:
        logger.error("job_unparseable", raw=raw[:200])
        await client.lrem(settings.QUEUE_PROCESSING, 1, raw)
        return

    job_id = job.get("job_id", "unknown")

    # Stamp pickup time on the in-flight copy so the watchdog measures the
    # right interval. The copy is found by value, never by position: with two
    # workers, another job can land at the head between our pop and this write,
    # and overwriting index 0 would silently destroy it. MULTI makes the swap
    # atomic, so a crash cannot leave the job in neither form.
    job["picked_up_at"] = time.time()
    stamped = json.dumps(job)
    try:
        async with client.pipeline(transaction=True) as pipe:
            pipe.lrem(settings.QUEUE_PROCESSING, 1, raw)
            pipe.lpush(settings.QUEUE_PROCESSING, stamped)
            await pipe.execute()
        raw = stamped
    except Exception as e:
        logger.debug("picked_up_stamp_failed", job_id=job_id, error=str(e))

    logger.info("job_picked_up", job_id=job_id, event_type=job.get("event_type"))
    await events.publish(
        events.JOB_PICKED_UP,
        job_id=job_id,
        event_type=job.get("event_type"),
        repo=job.get("payload", {}).get("repo"),
        pr_number=job.get("payload", {}).get("pr_number"),
        attempt=job.get("retries", 0) + 1,
    )

    if await is_already_processed(client, job_id):
        logger.info("job_duplicate_skipped", job_id=job_id)
        await events.publish(events.JOB_DUPLICATE, job_id=job_id)
        await client.lrem(settings.QUEUE_PROCESSING, 1, raw)
        return

    if job.get("retries", 0) >= settings.max_retries:
        await send_to_dlq(client, job, "max_retries_exceeded")
        await client.lrem(settings.QUEUE_PROCESSING, 1, raw)
        return

    started = time.time()
    try:
        await process_job(job)
    except Exception as e:
        logger.error("job_failed", job_id=job_id, error=str(e))
        await events.publish(
            events.JOB_FAILED, job_id=job_id, error=str(e)[:300]
        )
        await client.lrem(settings.QUEUE_PROCESSING, 1, raw)

        if job.get("retries", 0) + 1 > settings.max_retries:
            await send_to_dlq(client, job, f"max_retries_exceeded: {e}")
        else:
            await schedule_retry(client, job, str(e))
        return

    await mark_as_done(client, job_id)
    await client.lrem(settings.QUEUE_PROCESSING, 1, raw)
    duration = time.time() - started
    logger.info("job_completed", job_id=job_id, duration_s=round(duration, 2))
    await events.publish(
        events.JOB_COMPLETED, job_id=job_id, duration_seconds=round(duration, 2)
    )


# ─── Main loop ────────────────────────────────────────────────────────────────


async def run_consumer(max_jobs: int | None = None) -> int:
    """
    Consumer loop. Returns the number of jobs handled.

    `max_jobs` bounds the loop so tests (and the demo script) can run it to
    completion instead of forever.
    """
    client = await get_redis()
    logger.info(
        "consumer_started", queue=settings.QUEUE_MAIN, demo_mode=settings.demo_mode
    )

    handled = 0
    while not _shutdown.is_set():
        if max_jobs is not None and handled >= max_jobs:
            break
        try:
            # A finite timeout rather than 0: a blocking-forever pop cannot
            # notice a shutdown signal, so the container has to be SIGKILLed
            # on deploy. The value is configurable because on metered Redis
            # it determines the monthly command bill — see config.py.
            raw = await client.brpoplpush(
                settings.QUEUE_MAIN,
                settings.QUEUE_PROCESSING,
                timeout=settings.queue_block_timeout_seconds,
            )
            if not raw:
                continue

            await handle_one(client, raw)
            handled += 1

        except asyncio.CancelledError:
            logger.info("consumer_cancelled")
            break
        except Exception as e:
            logger.error("consumer_loop_error", error=str(e))
            await asyncio.sleep(5)

    logger.info("consumer_stopped", jobs_handled=handled)
    return handled


def _install_signal_handlers(loop: asyncio.AbstractEventLoop) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _shutdown.set)
        except NotImplementedError:  # pragma: no cover - Windows
            pass


async def main() -> None:
    setup_logging()
    loop = asyncio.get_running_loop()
    _install_signal_handlers(loop)
    try:
        await run_consumer()
    finally:
        await close_redis()


if __name__ == "__main__":
    asyncio.run(main())
