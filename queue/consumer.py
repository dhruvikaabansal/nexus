"""
Queue Consumer — the agent worker process.

How it works:
  1. Blocks on BRPOPLPUSH — atomically moves job from MAIN → PROCESSING queue
     so if we crash mid-job, the watchdog can recover it.
  2. Checks idempotency — skip if already processed.
  3. Runs the LangGraph agent pipeline.
  4. On success → remove from PROCESSING, mark as done.
  5. On failure → increment retry counter, exponential backoff, requeue.
  6. After MAX_RETRIES → send to Dead Letter Queue, alert Slack.
"""

import asyncio
import json
import time

import redis.asyncio as aioredis

from config import get_settings
from memory.redis_store import get_redis
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)


async def is_already_processed(client, job_id: str) -> bool:
    """Idempotency check — have we successfully handled this job before?"""
    return bool(await client.get(f"nexus:done:{job_id}"))


async def mark_as_done(client, job_id: str):
    """Mark job as successfully completed. TTL 24h prevents re-processing."""
    await client.setex(f"nexus:done:{job_id}", 86400, "1")


async def send_to_dlq(client, job: dict, reason: str):
    """Dead Letter Queue — park jobs that keep failing for manual inspection."""
    job["dlq_reason"] = reason
    job["dlq_at"] = time.time()
    await client.lpush(settings.QUEUE_DEAD_LETTER, json.dumps(job))
    logger.error("job_sent_to_dlq", job_id=job["job_id"], reason=reason)

    # Alert team on Slack
    try:
        from tools.slack_tools import send_slack_message
        await send_slack_message(
            f"🚨 *Nexus DLQ Alert*\n"
            f"Job `{job['job_id']}` failed after {settings.max_retries} retries.\n"
            f"Reason: {reason}\n"
            f"PR: #{job['payload'].get('pr_number', 'N/A')}\n"
            f"Manual review required."
        )
    except Exception as e:
        logger.error("slack_alert_failed", error=str(e))


async def process_job(job: dict):
    """Hand off job to the LangGraph agent pipeline."""
    # Import here to avoid circular imports at module load
    from graph.nexus_graph import run_nexus_pipeline

    await run_nexus_pipeline(
        event_type=job["event_type"],
        payload=job["payload"],
    )


async def run_consumer():
    """
    Main consumer loop.
    Runs forever, picking up jobs one at a time from the queue.
    """
    client = await get_redis()
    logger.info("consumer_started", queue=settings.QUEUE_MAIN)

    while True:
        try:
            # ── STEP 1: Atomic pop into processing queue ──────────────────
            # BRPOPLPUSH blocks until a job is available (timeout=0 = forever).
            # Atomically: removes from MAIN, pushes to PROCESSING.
            # If we crash here, watchdog will requeue from PROCESSING.
            raw = await client.brpoplpush(
                settings.QUEUE_MAIN,
                settings.QUEUE_PROCESSING,
                timeout=0,
            )

            if not raw:
                continue

            job = json.loads(raw)
            job_id = job["job_id"]
            logger.info("job_picked_up", job_id=job_id, event_type=job["event_type"])

            # ── STEP 2: Idempotency check ─────────────────────────────────
            if await is_already_processed(client, job_id):
                logger.info("job_duplicate_skipped", job_id=job_id)
                await client.lrem(settings.QUEUE_PROCESSING, 1, raw)
                continue

            # ── STEP 3: Retry limit check ─────────────────────────────────
            retry_count = job.get("retries", 0)
            if retry_count >= settings.max_retries:
                await send_to_dlq(client, job, "max_retries_exceeded")
                await client.lrem(settings.QUEUE_PROCESSING, 1, raw)
                continue

            # ── STEP 4: Run agent pipeline ────────────────────────────────
            try:
                await process_job(job)

                # Success path
                await mark_as_done(client, job_id)
                await client.lrem(settings.QUEUE_PROCESSING, 1, raw)
                logger.info("job_completed", job_id=job_id)

            except Exception as e:
                logger.error("job_failed", job_id=job_id, error=str(e), retry=retry_count)

                # ── STEP 5: Exponential backoff + requeue ─────────────────
                # Retry 0 → wait 60s, Retry 1 → wait 120s, Retry 2 → wait 240s
                wait_seconds = 60 * (2 ** retry_count)
                logger.info("retrying_after", seconds=wait_seconds, job_id=job_id)
                await asyncio.sleep(wait_seconds)

                # Update retry count and push back to main queue
                job["retries"] = retry_count + 1
                job["last_error"] = str(e)
                job["last_failed_at"] = time.time()

                await client.lrem(settings.QUEUE_PROCESSING, 1, raw)
                await client.lpush(settings.QUEUE_MAIN, json.dumps(job))

        except asyncio.CancelledError:
            logger.info("consumer_shutting_down")
            break
        except Exception as e:
            # Unexpected error in consumer loop itself — log and keep running
            logger.error("consumer_loop_error", error=str(e))
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(run_consumer())
