import json
import time
from memory.redis_store import get_redis
from config import get_settings
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)


async def enqueue_event(event_type: str, payload: dict) -> str:
    """
    Push an event onto the main queue.

    Each job has:
      - event_type: what happened (pr_opened, pr_merged, schedule_standup)
      - payload:    the raw data (PR number, repo, author, etc.)
      - enqueued_at: timestamp for watchdog timeout detection
      - job_id:     unique ID for idempotency checks
    """
    client = await get_redis()

    job_id = f"{event_type}:{payload.get('pr_number', '')}:{int(time.time())}"

    job = {
        "job_id": job_id,
        "event_type": event_type,
        "payload": payload,
        "enqueued_at": time.time(),
        "retries": 0,
    }

    await client.lpush(settings.QUEUE_MAIN, json.dumps(job))
    logger.info("event_enqueued", job_id=job_id, event_type=event_type)
    return job_id
