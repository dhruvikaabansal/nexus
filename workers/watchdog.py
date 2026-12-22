"""
Watchdog — the process that makes "at-least-once" true rather than aspirational.

Two responsibilities, run on a fixed interval:

  1. **Recover stuck jobs.** Anything sitting in the PROCESSING queue longer
     than PROCESSING_TIMEOUT_SECONDS means the worker that claimed it died.
     Requeue it, or DLQ it if it has already burned its retries.

  2. **Promote delayed retries.** The consumer schedules failed jobs into a
     sorted set scored by ready-at time instead of sleeping on them. The
     watchdog moves them back to the main queue when they come due.

Running this separately from the consumer is deliberate: a bug in recovery
logic cannot then take down job processing, and vice versa.
"""

from __future__ import annotations

import asyncio
import json
import signal
import sys
import time
from datetime import datetime

from config import get_settings
from memory.redis_store import close_redis, get_redis
from utils import events
from utils.logger import get_logger, setup_logging

settings = get_settings()
logger = get_logger(__name__)

_shutdown = asyncio.Event()


async def promote_due_retries(client, now: float | None = None) -> int:
    """Move every delayed job whose retry time has arrived back to MAIN."""
    now = now if now is not None else time.time()
    due = await client.zrangebyscore(settings.QUEUE_DELAYED, "-inf", now)

    promoted = 0
    for raw in due:
        # Remove first: if two watchdogs race, only the one that actually
        # removed the member gets to requeue it.
        if await client.zrem(settings.QUEUE_DELAYED, raw):
            await client.lpush(settings.QUEUE_MAIN, raw)
            promoted += 1
            try:
                job_id = json.loads(raw).get("job_id")
            except json.JSONDecodeError:
                job_id = "unparseable"
            logger.info("retry_promoted", job_id=job_id)

    return promoted


async def recover_stuck_jobs(client, now: float | None = None) -> dict[str, int]:
    """Requeue or DLQ anything that has been in PROCESSING too long."""
    now = now if now is not None else time.time()
    in_flight = await client.lrange(settings.QUEUE_PROCESSING, 0, -1)

    requeued = 0
    dead_lettered = 0

    for raw in in_flight:
        try:
            job = json.loads(raw)
        except json.JSONDecodeError:
            logger.error("watchdog_bad_job_format")
            await client.lrem(settings.QUEUE_PROCESSING, 1, raw)
            continue

        # Measure from pickup, not from enqueue. A job that queued for an hour
        # behind other work has not been "processing" for an hour.
        reference = job.get("picked_up_at") or job.get("enqueued_at") or now
        elapsed = now - reference

        if elapsed <= settings.processing_timeout_seconds:
            continue

        logger.warning(
            "watchdog_found_stuck_job",
            job_id=job.get("job_id"),
            elapsed_seconds=int(elapsed),
        )

        # Remove first so a concurrent watchdog cannot double-requeue.
        if not await client.lrem(settings.QUEUE_PROCESSING, 1, raw):
            continue

        job["retries"] = job.get("retries", 0) + 1
        job["picked_up_at"] = None
        job["watchdog_requeued_at"] = now

        if job["retries"] > settings.max_retries:
            job["dlq_reason"] = "watchdog_max_retries"
            job["dlq_at"] = now
            await client.lpush(settings.QUEUE_DEAD_LETTER, json.dumps(job))
            dead_lettered += 1
            logger.error("watchdog_sent_to_dlq", job_id=job.get("job_id"))
            await events.publish(
                events.JOB_DLQ,
                job_id=job.get("job_id"),
                reason="watchdog_max_retries",
            )
        else:
            await client.lpush(settings.QUEUE_MAIN, json.dumps(job))
            requeued += 1
            logger.info(
                "watchdog_requeued",
                job_id=job.get("job_id"),
                attempt=job["retries"],
            )
            await events.publish(
                events.WATCHDOG_REQUEUE,
                job_id=job.get("job_id"),
                attempt=job["retries"],
                stuck_seconds=int(elapsed),
            )

    return {"requeued": requeued, "dead_lettered": dead_lettered}


async def maybe_enqueue_standup(client, now: datetime | None = None) -> int:
    """
    Enqueue the daily standup once the configured hour has arrived.

    The README advertises a daily standup; without this, nothing ever fired one
    and the feature only existed behind a manual endpoint.

    Two properties matter:

    - **Once per day, per repo.** A Redis key holds the date we last ran. The
      watchdog wakes every minute, so without that marker it would enqueue a
      standup sixty times an hour.
    - **Survives restarts.** The marker is in Redis rather than in memory, so
      restarting the watchdog at 09:30 doesn't post a second standup.

    Late is fine and deliberate: if the machine was asleep at 09:00 and starts
    at 11:00, the standup still goes out. A missed standup is worse than a
    late one.
    """
    if not settings.standup_enabled:
        return 0

    repos = settings.standup_repo_list
    if not repos:
        logger.warning("standup_enabled_but_no_repos")
        return 0

    now = now or datetime.now()
    if now.hour < settings.standup_hour:
        return 0

    from workers.producer import enqueue_event

    today = now.date().isoformat()
    enqueued = 0

    for repo in repos:
        marker = f"nexus:standup:last:{repo}"
        # SET NX is atomic, so two watchdogs racing produce one standup.
        claimed = await client.set(marker, today, nx=True, ex=60 * 60 * 36)
        if not claimed:
            if await client.get(marker) == today:
                continue
            await client.set(marker, today, ex=60 * 60 * 36)

        await enqueue_event("schedule_standup", {"repo": repo})
        enqueued += 1
        logger.info("standup_scheduled", repo=repo, date=today)

    return enqueued


async def watchdog_cycle(client) -> dict[str, int]:
    """One full pass. Exposed separately so tests can call it directly."""
    now = time.time()
    promoted = await promote_due_retries(client, now)
    recovered = await recover_stuck_jobs(client, now)
    standups = await maybe_enqueue_standup(client)
    return {"promoted": promoted, **recovered, "standups": standups}


async def run_watchdog(max_cycles: int | None = None) -> int:
    client = await get_redis()
    logger.info(
        "watchdog_started",
        interval=settings.watchdog_interval_seconds,
        timeout=settings.processing_timeout_seconds,
    )

    cycles = 0
    while not _shutdown.is_set():
        if max_cycles is not None and cycles >= max_cycles:
            break
        try:
            # Sleep in short slices so shutdown is responsive even with a
            # 60-second interval.
            slept = 0.0
            while slept < settings.watchdog_interval_seconds and not _shutdown.is_set():
                await asyncio.sleep(min(1.0, settings.watchdog_interval_seconds - slept))
                slept += 1.0
            if _shutdown.is_set():
                break

            result = await watchdog_cycle(client)
            cycles += 1
            if any(result.values()):
                logger.info("watchdog_cycle_done", **result)

        except asyncio.CancelledError:
            logger.info("watchdog_cancelled")
            break
        except Exception as e:
            logger.error("watchdog_error", error=str(e))
            await asyncio.sleep(10)

    logger.info("watchdog_stopped", cycles=cycles)
    return cycles


def _install_signal_handlers(loop: asyncio.AbstractEventLoop) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _shutdown.set)
        except NotImplementedError:  # pragma: no cover - Windows
            pass


async def main(once: bool = False) -> None:
    setup_logging()
    _install_signal_handlers(asyncio.get_running_loop())
    try:
        if once:
            # One pass on demand, to recover a job without waiting for the timer.
            print(await watchdog_cycle(await get_redis()))
        else:
            await run_watchdog()
    finally:
        await close_redis()


if __name__ == "__main__":
    asyncio.run(main(once="--once" in sys.argv))
