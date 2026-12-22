"""
Producer — puts work on the queue.

Job IDs are derived from the GitHub delivery ID when one is available. GitHub
retries webhook deliveries it believes failed, reusing the delivery ID, so
keying on it means a retried delivery is recognised as the same job and
skipped by the consumer's idempotency check. The previous scheme included
`int(time.time())`, which made every retry look like new work and produced
duplicate reviews on the same PR.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from config import get_settings
from memory.redis_store import get_redis
from utils import events
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)


def build_job_id(event_type: str, payload: dict[str, Any]) -> str:
    """Stable identity for a unit of work."""
    delivery_id = payload.get("delivery_id")
    if delivery_id and delivery_id != "unknown":
        return f"{event_type}:{delivery_id}"

    pr_number = payload.get("pr_number")
    if pr_number is not None:
        return f"{event_type}:{payload.get('repo', '')}:{pr_number}"

    # Scheduled work: one per repo per hour, so a double-fired cron is a no-op.
    bucket = int(time.time() // 3600)
    return f"{event_type}:{payload.get('repo', '')}:{bucket}:{uuid.uuid4().hex[:6]}"


def build_manual_job_id(event_type: str, payload: dict[str, Any]) -> str:
    """
    Identity for work a person asked for.

    Always unique. The idempotency check exists to absorb GitHub's automatic
    redeliveries; someone pressing the button again wants another review, and a
    stable ID made every repeat within 24 hours a silent no-op.
    """
    target = f"{payload.get('repo', '')}:{payload.get('pr_number', '-')}"
    return f"{event_type}:{target}:manual:{uuid.uuid4().hex[:8]}"


async def enqueue_event(
    event_type: str,
    payload: dict[str, Any],
    job_id: str | None = None,
) -> str:
    """
    Push an event onto the main queue and return its job ID.

    Job shape:
      job_id       stable identity, used for idempotency
      event_type   pr_opened | pr_merged | schedule_standup
      payload      repo, pr_number, author, ...
      enqueued_at  when it entered the queue
      picked_up_at set by the consumer; the watchdog's stuck-job clock
      retries      attempt counter
    """
    client = await get_redis()
    job_id = job_id or build_job_id(event_type, payload)

    job = {
        "job_id": job_id,
        "event_type": event_type,
        "payload": payload,
        "enqueued_at": time.time(),
        "picked_up_at": None,
        "retries": 0,
    }

    await client.lpush(settings.QUEUE_MAIN, json.dumps(job))
    logger.info("event_enqueued", job_id=job_id, event_type=event_type)
    await events.publish(
        events.JOB_ENQUEUED,
        job_id=job_id,
        event_type=event_type,
        repo=payload.get("repo"),
        pr_number=payload.get("pr_number"),
    )
    return job_id


async def queue_depths() -> dict[str, int]:
    """Queue sizes — used by /health and the dashboard."""
    client = await get_redis()
    return {
        "main": await client.llen(settings.QUEUE_MAIN),
        "processing": await client.llen(settings.QUEUE_PROCESSING),
        "delayed": await client.zcard(settings.QUEUE_DELAYED),
        "dead_letter": await client.llen(settings.QUEUE_DEAD_LETTER),
    }
