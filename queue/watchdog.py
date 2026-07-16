"""
Watchdog — runs as a separate process, checks PROCESSING queue every N seconds.

If a job has been in the PROCESSING queue for longer than PROCESSING_TIMEOUT_SECONDS
it means the consumer crashed mid-job. The watchdog requeues it automatically.

This implements the "at-least-once delivery" guarantee.
"""

import asyncio
import json
import time

from config import get_settings
from memory.redis_store import get_redis
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)


async def run_watchdog():
    client = await get_redis()
    logger.info(
        "watchdog_started",
        interval=settings.watchdog_interval_seconds,
        timeout=settings.processing_timeout_seconds,
    )

    while True:
        try:
            await asyncio.sleep(settings.watchdog_interval_seconds)

            # Get all jobs currently in the PROCESSING queue
            stuck_jobs = await client.lrange(settings.QUEUE_PROCESSING, 0, -1)

            if not stuck_jobs:
                logger.debug("watchdog_nothing_stuck")
                continue

            now = time.time()
            requeued = 0

            for raw in stuck_jobs:
                try:
                    job = json.loads(raw)
                    picked_at = job.get("enqueued_at", now)
                    elapsed = now - picked_at

                    if elapsed > settings.processing_timeout_seconds:
                        logger.warning(
                            "watchdog_found_stuck_job",
                            job_id=job["job_id"],
                            elapsed_seconds=int(elapsed),
                        )

                        # Remove from PROCESSING
                        await client.lrem(settings.QUEUE_PROCESSING, 1, raw)

                        # Increment retry count
                        job["retries"] = job.get("retries", 0) + 1
                        job["watchdog_requeued_at"] = now

                        if job["retries"] >= settings.max_retries:
                            # Too many attempts — send to DLQ
                            job["dlq_reason"] = "watchdog_max_retries"
                            job["dlq_at"] = now
                            await client.lpush(settings.QUEUE_DEAD_LETTER, json.dumps(job))
                            logger.error("watchdog_sent_to_dlq", job_id=job["job_id"])
                        else:
                            # Requeue for retry
                            await client.lpush(settings.QUEUE_MAIN, json.dumps(job))
                            requeued += 1
                            logger.info(
                                "watchdog_requeued",
                                job_id=job["job_id"],
                                retry_number=job["retries"],
                            )

                except (json.JSONDecodeError, KeyError) as e:
                    logger.error("watchdog_bad_job_format", error=str(e))
                    continue

            if requeued:
                logger.info("watchdog_cycle_done", requeued=requeued)

        except asyncio.CancelledError:
            logger.info("watchdog_shutting_down")
            break
        except Exception as e:
            logger.error("watchdog_error", error=str(e))
            await asyncio.sleep(10)


if __name__ == "__main__":
    asyncio.run(run_watchdog())
